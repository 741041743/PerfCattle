"""Reports page: archived report list with reload, open and ZIP export."""
from __future__ import annotations

import os
from dataclasses import replace as dataclass_replace

from logzero import logger
from PySide6.QtCore import QThreadPool, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from perfcattle.desktop import i18n, icons
from perfcattle.desktop.file_actions import open_in_file_manager
from perfcattle.desktop.theme import (
    COLORS,
    Card,
    PageHeader,
    section_header,
    set_status_pill,
    set_variant,
    status_state,
)
from perfcattle.desktop.widgets.log_panel import LogPanel
from perfcattle.desktop.widgets.report_table import (
    ReportCardView,
    ReportTable,
    health_choices,
    report_type_choices,
)
from perfcattle.desktop.workers import ServiceWorker, format_exception
from perfcattle.report.presentation import card_enrichment_from_report


class ReportsPage(QWidget):
    """List archived reports and dispatch open/export operations on workers."""

    reportOpened = Signal(object)
    sceneOpened = Signal(str)
    reportExported = Signal(str)
    reportChanged = Signal(object)
    CARD_ENRICH_CONCURRENCY = 2
    CARD_ENRICH_BATCH_SIZE = 12

    def __init__(
        self,
        service,
        parent=None,
        worker_runner=None,
        log_panel=None,
        folder_opener=None,
    ):
        super().__init__(parent)
        self.setObjectName("reportsPage")
        self._service = service
        self._worker_runner = worker_runner
        self._workers = set()
        self._log_panel = log_panel
        self._folder_opener = folder_opener
        self._closed = False
        self._loaded = False
        self._list_seq = 0
        self._open_seq = 0
        self._export_seq = 0
        self._list_token = None
        self._open_token = None
        self._export_token = None
        self.reports = []
        self.current_report = None
        self.report_type_filter = ""
        self.health_filter = ""
        self.view_mode = "table"
        self._card_dirty = True
        self._card_enrichment_cache = {}
        self._card_enrich_failed = set()
        self._card_enrich_keys = set()
        self._card_enrich_pending = []
        self._card_enrich_inflight = set()
        self._card_enrich_token = 0
        self._reload_timer = QTimer(self)
        self._reload_timer.setSingleShot(True)
        # Resolve ``reload`` at timeout so callers/tests can replace it.
        self._reload_timer.timeout.connect(lambda: self.reload())

        self._build_ui()
        self._connect_controls()
        self._set_status("就绪")

    # ------------------------------------------------------------------- UI

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(14)

        header = PageHeader(
            "报告",
            "浏览、打开并导出已归档的性能报告，双击行可直接查看详情",
            self,
        )
        self.status_label = QLabel("就绪", header)
        self.status_label.setObjectName("reportsStatusLabel")
        set_status_pill(self.status_label, "就绪", "idle")
        header.actions.addWidget(self.status_label)
        root.addWidget(header)

        toolbar_card = Card(self, margins=(12, 10, 12, 10), spacing=0)
        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(8)

        self.filter_edit = QLineEdit(toolbar_card)
        self.filter_edit.setObjectName("reportsFilterEdit")
        self.filter_edit.setPlaceholderText("搜索场景 / 应用 / 平台 / 设备…")
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.addAction(
            icons.icon("search", COLORS["subtle"], 15),
            QLineEdit.LeadingPosition,
        )
        self.filter_edit.setMinimumWidth(260)
        self.filter_edit.textChanged.connect(self._on_filter_changed)

        self.type_combo = QComboBox(toolbar_card)
        self.type_combo.setObjectName("reportsTypeFilter")
        self.type_combo.addItem("全部类型", "")
        for value, label in report_type_choices():
            self.type_combo.addItem(label, value)
        self.type_combo.setMinimumWidth(112)

        self.health_combo = QComboBox(toolbar_card)
        self.health_combo.setObjectName("reportsHealthFilter")
        self.health_combo.addItem("全部健康度", "")
        for value, label in health_choices():
            self.health_combo.addItem(label, value)
        self.health_combo.setMinimumWidth(104)

        self.table_view_button = QPushButton("表格视图", toolbar_card)
        self.table_view_button.setObjectName("reportsTableViewButton")
        self.table_view_button.setCheckable(True)
        self.table_view_button.setChecked(True)
        self.card_view_button = QPushButton("卡片视图", toolbar_card)
        self.card_view_button.setObjectName("reportsCardViewButton")
        self.card_view_button.setCheckable(True)
        set_variant(self.table_view_button, "primary")

        self.reload_button = QPushButton(
            icons.icon("refresh", COLORS["text_secondary"], 15), "刷新", toolbar_card
        )
        self.reload_button.setObjectName("reportsReloadButton")
        self.open_button = QPushButton(
            icons.icon("external", "#ffffff", 15), "打开", toolbar_card
        )
        self.open_button.setObjectName("reportsOpenButton")
        set_variant(self.open_button, "primary")
        self.export_button = QPushButton(
            icons.icon("export", COLORS["text_secondary"], 15), "导出", toolbar_card
        )
        self.export_button.setObjectName("reportsExportButton")
        self.open_folder_button = QPushButton(
            icons.icon("folder", COLORS["text_secondary"], 15),
            "打开目录",
            toolbar_card,
        )
        self.open_folder_button.setObjectName("reportsOpenFolderButton")

        toolbar.addWidget(self.filter_edit, 1)
        toolbar.addWidget(self.type_combo)
        toolbar.addWidget(self.health_combo)
        toolbar.addWidget(self.table_view_button)
        toolbar.addWidget(self.card_view_button)
        toolbar.addWidget(self.reload_button)
        toolbar.addWidget(self.open_button)
        toolbar.addWidget(self.export_button)
        toolbar.addWidget(self.open_folder_button)
        toolbar_card.layout().addLayout(toolbar)
        root.addWidget(toolbar_card)

        self.table_card = Card(self, margins=(12, 10, 12, 12), spacing=8)
        self.table_title_label = QLabel("共 0 个", self.table_card)
        self.table_title_label.setProperty("role", "sectionSubtitle")
        self.table_card.layout().addWidget(
            section_header(
                "报告列表",
                right_widget=self.table_title_label,
                parent=self.table_card,
            )
        )
        self.view_stack = QStackedWidget(self.table_card)
        self.table = ReportTable(self.table_card)
        self.card_view = ReportCardView(self.table_card)
        self.view_stack.addWidget(self.table)
        self.view_stack.addWidget(self.card_view)
        self.table_card.layout().addWidget(self.view_stack, 1)
        self.card_footer = QWidget(self.table_card)
        footer_layout = QHBoxLayout(self.card_footer)
        footer_layout.setContentsMargins(0, 0, 0, 0)
        footer_layout.setSpacing(8)
        self.card_enrich_status_label = QLabel("", self.card_footer)
        self.card_enrich_status_label.setProperty("role", "muted")
        self.load_more_button = QPushButton("加载更多", self.card_footer)
        self.load_more_button.setObjectName("reportsLoadMoreButton")
        footer_layout.addWidget(self.card_enrich_status_label, 1)
        footer_layout.addWidget(self.load_more_button)
        self.card_footer.setVisible(False)
        self.table_card.layout().addWidget(self.card_footer)
        root.addWidget(self.table_card, 3)

        self.log_panel = (
            self._log_panel if self._log_panel is not None else LogPanel(self)
        )
        self.log_panel.setMinimumHeight(150)
        root.addWidget(self.log_panel, 1)

    def _on_filter_changed(self, _text):
        self._apply_filter()

    @staticmethod
    def _report_value(report, key):
        if isinstance(report, dict):
            return report.get(key)
        return getattr(report, key, None)

    def _filtered_reports(self):
        keyword = self.filter_edit.text().strip().casefold()
        report_type = str(self.report_type_filter or "").strip().casefold()
        health = str(self.health_filter or "").strip().casefold()
        if not keyword and not report_type and not health:
            return list(self.reports)
        filtered = []
        for report in self.reports:
            if report_type:
                value = str(
                    self._report_value(report, "report_type") or ""
                ).strip().casefold()
                if value != report_type:
                    continue
            if health:
                value = str(
                    self._report_value(report, "health") or ""
                ).strip().casefold()
                if value != health:
                    continue
            if keyword:
                values = [
                    self._report_value(report, key)
                    for key in (
                        "scene", "app", "platform", "devices", "ctime",
                        "report_type", "health", "summary",
                    )
                ]
                haystack = " ".join(
                    str(value or "") for value in values
                ).casefold()
                if keyword not in haystack:
                    continue
            filtered.append(report)
        return filtered

    def _has_active_filter(self):
        return bool(
            self.filter_edit.text().strip()
            or self.report_type_filter
            or self.health_filter
        )

    def _apply_filter(self):
        filtered = self._filtered_reports()
        visible = [
            self._with_cached_enrichment(report) for report in filtered
        ]
        self.table.set_reports(visible)
        if self.view_mode == "card":
            self._refresh_card_view(filtered)
        else:
            self._card_dirty = True
            self._schedule_card_enrichment(filtered)
        if self._has_active_filter():
            self._update_count_label(len(filtered), len(self.reports))
        else:
            self._update_count_label(len(self.reports), len(self.reports))
        self._update_card_footer()

    # ------------------------------------------------------- card enrichment

    @staticmethod
    def _card_cache_key(report):
        scene = str(ReportsPage._report_value(report, "scene") or "")
        ctime = str(ReportsPage._report_value(report, "ctime") or "")
        fingerprint = str(
            ReportsPage._report_value(report, "fingerprint") or ""
        )
        return (scene, ctime, fingerprint)

    def _prepare_card_cache_after_reload(self, reports):
        valid_keys = set()
        for report in reports:
            try:
                valid_keys.add(self._card_cache_key(report))
            except Exception:
                continue
        self._card_enrich_keys = valid_keys
        self._card_enrich_token += 1
        self._card_enrich_pending = []
        self._card_enrich_failed.clear()
        if self._card_enrichment_cache:
            self._card_enrichment_cache = {
                key: value
                for key, value in self._card_enrichment_cache.items()
                if key in valid_keys
            }

    def _with_cached_enrichment(self, report):
        if not self._card_enrichment_cache:
            return report
        enrichment = self._card_enrichment_cache.get(
            self._card_cache_key(report)
        )
        if not enrichment:
            return report
        return self._with_enrichment(report, enrichment)

    def _with_enrichment(self, report, enrichment):
        if not enrichment:
            return report
        if isinstance(report, dict):
            merged = dict(report)
            merged.update(enrichment)
            return merged
        updates = {
            key: value
            for key, value in enrichment.items()
            if hasattr(report, key)
        }
        if not updates:
            return report
        try:
            return dataclass_replace(report, **updates)
        except (TypeError, ValueError):
            pass
        base = report.to_dict() if hasattr(report, "to_dict") else {}
        merged = dict(base) if isinstance(base, dict) else {}
        merged.update(enrichment)
        return merged

    def _refresh_card_view(self, filtered=None):
        if self.view_mode != "card":
            self._card_dirty = True
            return
        if filtered is None:
            filtered = self._filtered_reports()
        reports = [
            self._with_cached_enrichment(report) for report in filtered
        ]
        selected = self.table.selected_scene()
        self.card_view.set_reports(reports, selected_scene=selected)
        self._card_dirty = False
        self._schedule_card_enrichment(filtered)

    def _deactivate_card_enrichment(self):
        self._card_enrich_token += 1
        self._card_enrich_pending = []

    def _schedule_card_enrichment(self, reports):
        if self._closed or self._service_closed():
            return
        if not hasattr(self._service, "load_report"):
            return
        previous_failed = set(self._card_enrich_failed)
        fresh = []
        retries = []
        seen = set()
        for report in reports:
            scene = str(self._report_value(report, "scene") or "")
            if not scene:
                continue
            key = self._card_cache_key(report)
            if key in seen:
                continue
            seen.add(key)
            if (
                key in self._card_enrichment_cache
                or key in self._card_enrich_inflight
            ):
                continue
            if key in previous_failed:
                retries.append((scene, key))
            else:
                fresh.append((scene, key))
        budget = max(
            0,
            self.CARD_ENRICH_BATCH_SIZE - len(self._card_enrich_inflight),
        )
        selected = (fresh + retries)[:budget]
        # Only selected retry keys leave the failed set; keys truncated by
        # the batch budget keep their marker for the next activation.
        for _scene, key in selected:
            self._card_enrich_failed.discard(key)
        self._card_enrich_pending = selected
        self._pump_card_enrichment()
        self._update_card_footer()

    def _pump_card_enrichment(self):
        while (
            not self._closed
            and not self._service_closed()
            and self._card_enrich_pending
            and len(self._card_enrich_inflight)
            < self.CARD_ENRICH_CONCURRENCY
        ):
            scene, key = self._card_enrich_pending.pop(0)
            if (
                key in self._card_enrichment_cache
                or key in self._card_enrich_failed
                or key in self._card_enrich_inflight
            ):
                continue
            if not self._start_card_enrich(scene, key):
                break

    def _start_card_enrich(self, scene, key):
        service = self._service
        token = self._card_enrich_token

        def task():
            try:
                report = service.load_report(scene)
                enrichment = card_enrichment_from_report(report)
                return (token, scene, key), True, enrichment
            except Exception as exc:
                return (token, scene, key), False, format_exception(exc)

        worker = self._run_worker(task, on_result=self._on_card_enrich_result)
        if worker is None:
            return False
        self._card_enrich_inflight.add(key)
        return True

    def _on_card_enrich_result(self, outcome):
        _token, scene, key = outcome[0]
        ok, payload = outcome[1], outcome[2]
        self._card_enrich_inflight.discard(key)
        if self._closed:
            return
        if ok:
            if isinstance(payload, dict) and not (
                "presentation" in payload
                and ("logs" in payload or "metadata" in payload or "scene" in payload)
            ):
                enrichment = payload
            else:
                enrichment = card_enrichment_from_report(payload)
            if not enrichment:
                if key in self._card_enrich_keys:
                    self._card_enrich_failed.add(key)
            elif key in self._card_enrich_keys:
                self._card_enrichment_cache[key] = enrichment
                # Old-token results may still refresh a currently visible,
                # valid report; hidden views only receive the cache update.
                self._update_visible_report(scene, key, enrichment)
        elif key in self._card_enrich_keys:
            self._card_enrich_failed.add(key)
        self._pump_card_enrichment()
        self._update_card_footer()

    def _update_visible_report(self, scene, key, enrichment):
        updated = None
        for index, report in enumerate(self.reports):
            if self._card_cache_key(report) != key:
                continue
            updated = self._with_enrichment(report, enrichment)
            self.reports[index] = updated
            break
        if updated is None:
            return
        if self._has_active_filter():
            # Trusted health/summary/completeness updates can change filter
            # membership; re-apply filters so visible rows stay consistent.
            self._apply_filter()
            return
        cached = self._card_enrichment_cache.get(key, enrichment)
        visible = self._with_enrichment(updated, cached)
        if self.view_mode == "card":
            self.card_view.update_report(scene, visible)
        else:
            self.table.update_report(scene, visible)

    def _update_card_footer(self):
        footer = getattr(self, "card_footer", None)
        if footer is None:
            return
        if self.view_mode != "card" or self._closed:
            footer.setVisible(False)
            return
        pending_keys = {
            key for _scene, key in self._card_enrich_pending
        }
        missing = 0
        seen = set()
        for report in self._filtered_reports():
            scene = str(self._report_value(report, "scene") or "")
            if not scene:
                continue
            key = self._card_cache_key(report)
            if key in seen:
                continue
            seen.add(key)
            if (
                key in self._card_enrichment_cache
                or key in pending_keys
                or key in self._card_enrich_inflight
            ):
                continue
            missing += 1
        if missing:
            self.card_enrich_status_label.setText(
                i18n.tr(
                    "还有 {} 个报告未补全指标".format(missing),
                    "{} report(s) still need metric enrichment".format(
                        missing
                    ),
                )
            )
            footer.setVisible(True)
        else:
            footer.setVisible(False)

    def _load_more_card_enrichment(self, _checked=False):
        if self.view_mode != "card" or self._closed:
            return
        self._schedule_card_enrichment(self._filtered_reports())

    def retranslate(self):
        self._update_card_footer()

    def _update_count_label(self, visible, total):
        if not total:
            text = "共 0 个"
        elif visible == total:
            text = "共 {} 个".format(total)
        else:
            text = "显示 {} / {} 个".format(visible, total)
        label = getattr(self, "table_title_label", None)
        if label is not None:
            label.setText(text)

    def _sync_combo(self, combo, value):
        index = combo.findData(value)
        if index < 0:
            combo.addItem(value, value)
            index = combo.count() - 1
        if combo.currentIndex() == index:
            return
        combo.blockSignals(True)
        combo.setCurrentIndex(index)
        combo.blockSignals(False)

    def _on_type_combo_changed(self, _index):
        value = str(self.type_combo.currentData() or "").strip()
        if value == self.report_type_filter:
            return
        self.report_type_filter = value
        self._apply_filter()

    def _on_health_combo_changed(self, _index):
        value = str(self.health_combo.currentData() or "").strip()
        if value == self.health_filter:
            return
        self.health_filter = value
        self._apply_filter()

    def _connect_controls(self):
        self.reload_button.clicked.connect(self.reload)
        self.open_button.clicked.connect(self._open_selected)
        self.export_button.clicked.connect(self._export_selected)
        self.open_folder_button.clicked.connect(self._open_selected_folder)
        self.table.reportActivated.connect(self.open_report)
        self.card_view.reportActivated.connect(self.open_report)
        self.table.selectionChanged.connect(self._on_table_selection_changed)
        self.card_view.selectionChanged.connect(
            self._on_card_selection_changed
        )
        self.type_combo.currentIndexChanged.connect(self._on_type_combo_changed)
        self.health_combo.currentIndexChanged.connect(
            self._on_health_combo_changed
        )
        self.table_view_button.clicked.connect(
            lambda _checked=False: self.toggle_view("table")
        )
        self.card_view_button.clicked.connect(
            lambda _checked=False: self.toggle_view("card")
        )
        self.load_more_button.clicked.connect(
            self._load_more_card_enrichment
        )

    def _on_table_selection_changed(self, scene):
        if self.card_view.rowCount():
            self.card_view.select_scene(scene)

    def _on_card_selection_changed(self, scene):
        if scene and self.table.selected_scene() != scene:
            self.table.select_scene(scene)

    def selected_scene(self):
        """Return the unified selected report scene for the active view."""
        if self.view_mode == "card":
            scene = self.card_view.selected_scene()
            if scene:
                return scene
        return self.table.selected_scene()

    def _select_scene(self, scene):
        scene = str(scene or "")
        if not scene:
            return False
        found = self.table.select_scene(scene)
        if self.card_view.rowCount():
            self.card_view.select_scene(scene)
        return found

    # ---------------------------------------------------------------- helpers

    def _set_status(self, text):
        text = str(text)
        set_status_pill(self.status_label, text, status_state(text))

    def _log(self, message):
        self.log_panel.append(i18n.translate_text(str(message)))

    def _pool(self):
        pool = getattr(self._service, "worker_pool", None)
        if pool is None:
            pool = QThreadPool.globalInstance()
        return pool

    def _service_closed(self):
        try:
            closed = getattr(self._service, "is_closed", False)
            if callable(closed):
                closed = closed()
            return bool(closed)
        except Exception:
            return False

    def _reject_if_closed(self):
        if self._closed or self._service_closed():
            self._set_status("服务已关闭")
            self._log("服务已关闭，无法执行操作")
            return True
        return False

    def _run_worker(self, fn, args=(), kwargs=None, *, on_result=None, on_error=None):
        if self._closed or self._service_closed():
            return None
        if self._worker_runner is not None:
            try:
                return self._worker_runner(
                    fn, on_result=on_result, on_error=on_error
                )
            except Exception:
                logger.exception("worker runner failed")
                return None
        worker = ServiceWorker(fn, *(args or ()), **(kwargs or {}))
        try:
            worker.signals.worker = worker
        except Exception:
            pass
        if on_result is not None:
            worker.signals.result.connect(on_result)
        if on_error is not None:
            worker.signals.error.connect(on_error)
        worker.signals.finished.connect(self._on_worker_finished)
        self._workers.add(worker)
        self._pool().start(worker)
        return worker

    def _on_worker_finished(self):
        sender = self.sender()
        worker = getattr(sender, "worker", None)
        if worker is None and sender is not None:
            for item in list(self._workers):
                if item.signals is sender:
                    worker = item
                    break
        if worker is not None:
            self._workers.discard(worker)

    # ---------------------------------------------------------------- public

    def set_type_filter(self, report_type):
        """Filter the report list by report type ('' clears the filter)."""
        value = str(report_type or "").strip()
        self.report_type_filter = value
        self._sync_combo(self.type_combo, value)
        self._apply_filter()

    def set_health_filter(self, health):
        """Filter the report list by health state ('' clears the filter)."""
        value = str(health or "").strip()
        self.health_filter = value
        self._sync_combo(self.health_combo, value)
        self._apply_filter()

    def toggle_view(self, mode):
        """Switch the report list between ``table`` and ``card`` views."""
        mode = str(mode or "table").strip().lower()
        if mode not in ("table", "card"):
            mode = "table"
        previous = self.view_mode
        self.view_mode = mode
        target = self.card_view if mode == "card" else self.table
        self.view_stack.setCurrentWidget(target)
        self.table_view_button.setChecked(mode == "table")
        self.card_view_button.setChecked(mode == "card")
        set_variant(self.table_view_button, "primary" if mode == "table" else "")
        set_variant(self.card_view_button, "primary" if mode == "card" else "")
        if mode == "card":
            if self._card_dirty or previous != "card":
                self._refresh_card_view()
            else:
                self.card_view.select_scene(self.table.selected_scene())
                self._schedule_card_enrichment(self._filtered_reports())
        else:
            if previous != "table":
                self._deactivate_card_enrichment()
            self._apply_filter()

    def ensure_loaded(self):
        if not self._loaded:
            self._loaded = True
            self.reload()

    def reload(self):
        """Fetch the report list in a worker and populate the table."""
        if self._reject_if_closed():
            return
        self._list_seq += 1
        token = (self._list_seq,)
        self._list_token = token
        service = self._service
        self._set_status("正在加载报告…")
        self._log("刷新报告列表…")

        def task():
            try:
                return token, True, service.list_reports()
            except Exception as exc:
                return token, False, format_exception(exc)

        worker = self._run_worker(task, on_result=self._on_reports_result)
        if worker is None:
            self._set_status("服务已关闭")

    def _on_report_changed(self, payload=None):
        """Handle a report-affecting service event, debouncing the reload."""
        if self._closed or self._service_closed():
            return
        self.reportChanged.emit(payload or {})
        self.schedule_reload()

    def schedule_reload(self, delay_ms=150):
        """Schedule a debounced report list reload."""
        if self._closed or self._service_closed():
            return
        self._reload_timer.start(max(0, int(delay_ms)))

    def _on_reports_result(self, outcome):
        if self._closed:
            return
        token, ok, payload = outcome
        if token != self._list_token:
            return
        if ok:
            self._apply_reports(payload)
        else:
            self._on_reports_error(payload)

    def _apply_reports(self, reports):
        reports = list(reports or [])
        self.reports = reports
        self._prepare_card_cache_after_reload(reports)
        filter_text = self.filter_edit.text()
        selected = self.selected_scene()
        if self.filter_edit.text() != filter_text:
            self.filter_edit.blockSignals(True)
            self.filter_edit.setText(filter_text)
            self.filter_edit.blockSignals(False)
        self._apply_filter()
        if selected:
            self._select_scene(selected)
        if reports:
            self._set_status("共 {} 个报告".format(len(reports)))
            self._log("已加载 {} 个报告".format(len(reports)))
        else:
            self._set_status("暂无报告")
            self._log("暂无报告")

    def _on_reports_error(self, message):
        self._set_status("加载报告失败")
        self._log("[错误] 加载报告失败: {}".format(message))

    def open_report(self, scene=None):
        """Load ``scene`` in a worker and emit the resulting ReportData."""
        if self._reject_if_closed():
            return
        if scene is None:
            scene = self.selected_scene()
        scene = str(scene or "").strip()
        if not scene:
            self._set_status("请先选择报告")
            self._log("请先选择报告")
            return
        self._open_seq += 1
        token = (self._open_seq, scene)
        self._open_token = token
        service = self._service
        self._set_status("正在打开报告 {}…".format(scene))
        self._log("打开报告: {}".format(scene))

        def task():
            try:
                return token, True, service.load_report(scene)
            except Exception as exc:
                return token, False, format_exception(exc)

        worker = self._run_worker(task, on_result=self._on_open_result)
        if worker is None:
            self._set_status("服务已关闭")

    def _on_open_result(self, outcome):
        if self._closed:
            return
        token, ok, payload = outcome
        if token != self._open_token:
            return
        scene = token[1]
        if ok:
            self.current_report = payload
            self._select_scene(scene)
            self._set_status("已打开报告: {}".format(scene))
            self._log("已打开报告: {}".format(scene))
            self.sceneOpened.emit(scene)
            self.reportOpened.emit(payload)
        else:
            self._set_status("打开报告失败")
            self._log("[错误] 打开报告失败: {}".format(payload))

    def export_report(self, scene=None, destination=None):
        """Export ``scene`` as a package to ``destination`` in a worker."""
        if self._reject_if_closed():
            return
        if scene is None:
            scene = self.selected_scene()
        scene = str(scene or "").strip()
        if not scene:
            self._set_status("请先选择报告")
            self._log("请先选择报告")
            return
        if destination is None:
            default_name = "{}.zip".format(scene)
            path, _selected = QFileDialog.getSaveFileName(
                self, "导出报告", default_name, "ZIP (*.zip)"
            )
            if not path:
                return
            destination = path
        destination = str(destination)
        if not destination.strip():
            self._set_status("请选择导出路径")
            self._log("请选择导出路径")
            return
        self._export_seq += 1
        token = (self._export_seq, scene)
        self._export_token = token
        service = self._service
        self._set_status("正在导出报告 {}…".format(scene))
        self._log("导出报告: {} -> {}".format(scene, destination))

        def task():
            try:
                return token, True, service.export_report(scene, destination)
            except Exception as exc:
                return token, False, format_exception(exc)

        worker = self._run_worker(task, on_result=self._on_export_result)
        if worker is None:
            self._set_status("服务已关闭")

    def _on_export_result(self, outcome):
        if self._closed:
            return
        token, ok, payload = outcome
        if token != self._export_token:
            return
        scene = token[1]
        if ok:
            path = str(payload)
            self._set_status("报告已导出")
            self._log("报告已导出: {}".format(path))
            self.reportExported.emit(path)
        else:
            self._set_status("导出报告失败")
            self._log("[错误] 导出报告失败: {}".format(payload))

    # --------------------------------------------------------------- actions

    def _open_selected(self):
        scene = self.selected_scene()
        if not scene:
            self._set_status("请先选择报告")
            self._log("请先选择报告")
            return
        self.open_report(scene)

    def _export_selected(self):
        scene = self.selected_scene()
        if not scene:
            self._set_status("请先选择报告")
            self._log("请先选择报告")
            return
        self.export_report(scene, None)

    def _report_dir(self):
        service = self._service
        core = getattr(service, "core", service)
        store = getattr(core, "store", None)
        if store is None:
            store = getattr(service, "store", None)
        report_dir = getattr(store, "report_dir", None) if store is not None else None
        return str(report_dir) if report_dir else ""

    def _folder_target(self, scene=None):
        scene = str(scene or self.selected_scene() or "").strip()
        report_dir = self._report_dir()
        if report_dir and scene:
            candidate = os.path.join(report_dir, scene)
            if os.path.isdir(candidate):
                return os.path.abspath(candidate)
        if report_dir and os.path.isdir(report_dir):
            return os.path.abspath(report_dir)
        return None

    def open_folder(self, scene=None):
        """Reveal the selected (or root) report folder in the file manager."""
        folder = self._folder_target(scene)
        if not folder:
            self._set_status("找不到报告目录")
            self._log("找不到报告目录")
            return False
        opened = open_in_file_manager(folder, opener=self._folder_opener)
        if opened:
            self._set_status("已打开报告目录")
            self._log("打开目录: {}".format(folder))
        else:
            self._set_status("无法打开报告目录")
            self._log("[错误] 无法打开目录: {}".format(folder))
        return opened

    def _open_selected_folder(self):
        self.open_folder(self.selected_scene())

    # --------------------------------------------------------------- closing

    @property
    def is_closed(self):
        return self._closed

    def mark_closed(self):
        self._closed = True
        self._reload_timer.stop()
        self._deactivate_card_enrichment()

    def close(self):
        self.mark_closed()
        return super().close()

    def closeEvent(self, event):  # noqa: N802 - Qt override
        self.mark_closed()
        super().closeEvent(event)
