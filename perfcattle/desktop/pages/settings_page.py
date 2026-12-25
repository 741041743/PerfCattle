"""Settings page backed by the existing APM settings and selection caches."""
from __future__ import annotations

import os

from logzero import logger
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from perfcattle.core.selection_cache import ApmSelectionCache
from perfcattle.core.settings_cache import ApmSettingsCache
from perfcattle.desktop import i18n, icons
from perfcattle.desktop.theme import (
    COLORS,
    PageHeader,
    hline,
    set_status_pill,
    set_variant,
    status_state,
)

LANGUAGES = (("中文", "cn"), ("English", "en"))
PLATFORMS = ("Android", "iOS")

COLLECT_LABELS = {
    "collectCpu": "CPU",
    "collectMemory": "内存",
    "collectNetwork": "网络",
    "collectNetworkWifi": "仅 WiFi 网络",
    "collectFileIO": "文件 IO",
    "collectFps": "FPS",
    "collectFpsSurfaceView": "SurfaceView FPS",
    "collectRecordScreen": "录屏",
    "collectGpu": "GPU",
    "collectGpuStats": "GPU 扩展指标",
    "collectBattery": "电池",
    "collectMemoryDetail": "内存明细",
    "collectThermal": "温度",
    "collectCpuCore": "CPU 核心",
    "collectDisk": "磁盘",
    "collectEnergy": "能耗 (iOS)",
    "collectUnity": "Unity Profiler",
}


def _as_bool(value):
    if isinstance(value, bool):
        return value
    text = str(value if value is not None else "").strip().lower()
    return text in ("1", "true", "yes", "on")


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class SettingsPage(QWidget):
    """Edit desktop-relevant APM settings and inspect persisted selections."""

    settingsSaved = Signal(object)

    def __init__(
        self,
        service=None,
        parent=None,
        settings_cache=None,
        selection_cache=None,
    ):
        super().__init__(parent)
        self.setObjectName("settingsPage")
        self._service = service
        self._settings_cache = (
            settings_cache if settings_cache is not None else ApmSettingsCache
        )
        self._selection_cache = (
            selection_cache if selection_cache is not None else ApmSelectionCache
        )
        self.settings_cache = self._settings_cache
        self.selection_cache = self._selection_cache
        self.selections = {}
        self._build_ui()
        self._connect_controls()
        self.load()

    # ------------------------------------------------------------------- UI

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 18)
        root.setSpacing(14)

        header = PageHeader(
            "设置",
            "配置默认采集参数、采集指标与告警阈值，修改后请保存",
            self,
        )
        self.status_label = QLabel("", header)
        self.status_label.setObjectName("settingsStatusLabel")
        set_status_pill(self.status_label, "", "idle")
        header.actions.addWidget(self.status_label)
        root.addWidget(header)

        self.report_dir_label = QLabel("", self)
        self.report_dir_label.setObjectName("settingsReportDirLabel")
        self.report_dir_label.setTextInteractionFlags(
            Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard
        )
        root.addWidget(self.report_dir_label)

        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("settingsTabs")
        root.addWidget(self.tabs, 1)

        # --- basic tab
        basic = QWidget(self)
        basic_layout = QHBoxLayout(basic)
        basic_layout.setContentsMargins(18, 16, 18, 16)
        basic_layout.setSpacing(32)
        left_form = QFormLayout()
        left_form.setHorizontalSpacing(16)
        left_form.setVerticalSpacing(10)
        left_form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        right_form = QFormLayout()
        right_form.setHorizontalSpacing(16)
        right_form.setVerticalSpacing(10)
        right_form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.language_combo = QComboBox(basic)
        self.language_combo.setObjectName("languageCombo")
        for label, value in LANGUAGES:
            self.language_combo.addItem(label, value)
        self.language_combo.setMaximumWidth(220)
        self.language_combo.setToolTip(
            "保存界面语言偏好以兼容原版配置；桌面端界面当前为中文"
        )
        self.platform_combo = QComboBox(basic)
        self.platform_combo.setObjectName("defaultPlatformCombo")
        self.platform_combo.addItems(list(PLATFORMS))
        self.platform_combo.setMaximumWidth(220)
        self.package_edit = QLineEdit(basic)
        self.package_edit.setObjectName("defaultPackageEdit")
        self.package_edit.setPlaceholderText("默认包名 / Bundle ID")
        self.process_edit = QLineEdit(basic)
        self.process_edit.setObjectName("defaultProcessEdit")
        self.process_edit.setPlaceholderText("可选: pid:进程名")
        self.record_max_size_edit = QLineEdit(basic)
        self.record_max_size_edit.setObjectName("recordMaxSizeEdit")
        self.record_max_size_edit.setPlaceholderText("例如 720 / 1080")
        self.record_max_fps_edit = QLineEdit(basic)
        self.record_max_fps_edit.setObjectName("recordMaxFpsEdit")
        self.record_max_fps_edit.setPlaceholderText("例如 60")
        self.record_video_bitrate_edit = QLineEdit(basic)
        self.record_video_bitrate_edit.setObjectName("recordVideoBitRateEdit")
        self.record_video_bitrate_edit.setPlaceholderText("例如 4M")
        for edit in (
            self.package_edit,
            self.process_edit,
            self.record_max_size_edit,
            self.record_max_fps_edit,
            self.record_video_bitrate_edit,
        ):
            edit.setMaximumWidth(360)
        self.record_no_audio_check = QCheckBox("录制时静音", basic)
        self.record_no_audio_check.setObjectName("recordNoAudioCheck")
        left_form.addRow("语言", self.language_combo)
        left_form.addRow("默认平台", self.platform_combo)
        left_form.addRow("默认包名", self.package_edit)
        left_form.addRow("默认进程", self.process_edit)
        right_form.addRow("录制最大尺寸", self.record_max_size_edit)
        right_form.addRow("录制最大帧率", self.record_max_fps_edit)
        right_form.addRow("录制码率", self.record_video_bitrate_edit)
        right_form.addRow("音频", self.record_no_audio_check)
        left_col = QVBoxLayout()
        left_col.setContentsMargins(0, 0, 0, 0)
        left_col.setSpacing(10)
        left_title = QLabel("默认目标", basic)
        left_title.setProperty("role", "sectionTitle")
        left_col.addWidget(left_title)
        left_col.addLayout(left_form)
        left_col.addStretch(1)
        right_col = QVBoxLayout()
        right_col.setContentsMargins(0, 0, 0, 0)
        right_col.setSpacing(10)
        right_title = QLabel("录屏设置", basic)
        right_title.setProperty("role", "sectionTitle")
        right_col.addWidget(right_title)
        right_col.addLayout(right_form)
        right_col.addStretch(1)
        basic_layout.addLayout(left_col, 1)
        basic_layout.addLayout(right_col, 1)
        self.tabs.addTab(basic, "基础")

        # --- collection metrics tab
        collect_tab = QWidget(self)
        collect_layout = QVBoxLayout(collect_tab)
        collect_layout.setContentsMargins(16, 14, 16, 14)
        collect_layout.setSpacing(8)
        collect_header = QHBoxLayout()
        collect_header.setContentsMargins(0, 0, 0, 0)
        collect_header.setSpacing(8)
        collect_hint = QLabel(
            "勾选需要采集的指标；GPU 扩展、内存明细、温度等指标开销较高，按需开启。",
            collect_tab,
        )
        collect_hint.setProperty("role", "sectionSubtitle")
        collect_hint.setWordWrap(True)
        self.select_all_collect_button = QPushButton(
            "全选", collect_tab
        )
        self.select_all_collect_button.setObjectName("selectAllCollectButton")
        set_variant(self.select_all_collect_button, "link")
        self.clear_all_collect_button = QPushButton(
            "全不选", collect_tab
        )
        self.clear_all_collect_button.setObjectName("clearAllCollectButton")
        set_variant(self.clear_all_collect_button, "link")
        self.select_all_collect_button.clicked.connect(
            lambda: self._set_all_collect_checks(True)
        )
        self.clear_all_collect_button.clicked.connect(
            lambda: self._set_all_collect_checks(False)
        )
        collect_header.addWidget(collect_hint, 1)
        collect_header.addWidget(self.select_all_collect_button)
        collect_header.addWidget(self.clear_all_collect_button)
        collect_layout.addLayout(collect_header)
        scroll = QScrollArea(collect_tab)
        scroll.setWidgetResizable(True)
        holder = QWidget(scroll)
        grid = QGridLayout(holder)
        grid.setContentsMargins(8, 8, 8, 8)
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(12)
        grid.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.collect_checks = {}
        for index, (key, title) in enumerate(COLLECT_LABELS.items()):
            check = QCheckBox(title, holder)
            check.setObjectName("collect_{}".format(key))
            grid.addWidget(check, index // 3, index % 3)
            self.collect_checks[key] = check
        for column in range(3):
            grid.setColumnStretch(column, 1)
        scroll.setWidget(holder)
        collect_layout.addWidget(scroll, 1)
        self.tabs.addTab(collect_tab, "采集指标")

        # --- warnings / duration tab
        thresholds = QWidget(self)
        threshold_layout = QHBoxLayout(thresholds)
        threshold_layout.setContentsMargins(18, 16, 18, 16)
        threshold_layout.setSpacing(32)
        threshold_left = QFormLayout()
        threshold_left.setHorizontalSpacing(16)
        threshold_left.setVerticalSpacing(10)
        threshold_left.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        threshold_right = QFormLayout()
        threshold_right.setHorizontalSpacing(16)
        threshold_right.setVerticalSpacing(10)
        threshold_right.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.cpu_warning_spin = self._spin(thresholds, "cpuWarningSpin")
        self.mem_warning_spin = self._spin(thresholds, "memWarningSpin")
        self.fps_warning_spin = self._spin(thresholds, "fpsWarningSpin")
        self.gpu_warning_spin = self._spin(thresholds, "gpuWarningSpin")
        self.net_recv_warning_spin = self._spin(
            thresholds, "netRecvWarningSpin"
        )
        self.net_send_warning_spin = self._spin(
            thresholds, "netSendWarningSpin"
        )
        self.battery_warning_spin = self._spin(
            thresholds, "batteryWarningSpin"
        )
        self.duration_spin = self._spin(
            thresholds, "durationSpin", maximum=864000
        )
        threshold_left.addRow("CPU 告警阈值", self.cpu_warning_spin)
        threshold_left.addRow("内存告警阈值", self.mem_warning_spin)
        threshold_left.addRow("FPS 告警阈值", self.fps_warning_spin)
        threshold_left.addRow("GPU 告警阈值", self.gpu_warning_spin)
        threshold_right.addRow("网络下行告警 (KB)", self.net_recv_warning_spin)
        threshold_right.addRow("网络上行告警 (KB)", self.net_send_warning_spin)
        threshold_right.addRow("低电量告警 (%)", self.battery_warning_spin)
        threshold_right.addRow("采集时长 (分钟)", self.duration_spin)
        for spin, tip in (
            (self.cpu_warning_spin, "应用 CPU 使用率达到该值时在实时页高亮；0 表示关闭"),
            (self.mem_warning_spin, "内存达到该值时高亮；0 表示关闭"),
            (self.fps_warning_spin, "FPS 低于该值时高亮；0 表示关闭"),
            (self.gpu_warning_spin, "GPU 使用率达到该值时高亮；0 表示关闭"),
            (self.net_recv_warning_spin, "单次采样下行流量达到该值时高亮；0 表示关闭"),
            (self.net_send_warning_spin, "单次采样上行流量达到该值时高亮；0 表示关闭"),
            (self.battery_warning_spin, "电量低于或等于该值时高亮；0 表示关闭"),
            (self.duration_spin, "达到设定分钟后自动停止采集；0 表示手动停止"),
        ):
            spin.setToolTip(tip)
        threshold_left_col = QVBoxLayout()
        threshold_left_col.setContentsMargins(0, 0, 0, 0)
        threshold_left_col.setSpacing(10)
        threshold_left_title = QLabel("性能阈值", thresholds)
        threshold_left_title.setProperty("role", "sectionTitle")
        threshold_left_col.addWidget(threshold_left_title)
        threshold_left_col.addLayout(threshold_left)
        threshold_left_col.addStretch(1)
        threshold_right_col = QVBoxLayout()
        threshold_right_col.setContentsMargins(0, 0, 0, 0)
        threshold_right_col.setSpacing(10)
        threshold_right_title = QLabel("网络、电量与时长", thresholds)
        threshold_right_title.setProperty("role", "sectionTitle")
        threshold_right_col.addWidget(threshold_right_title)
        threshold_right_col.addLayout(threshold_right)
        threshold_right_col.addStretch(1)
        threshold_layout.addLayout(threshold_left_col, 1)
        threshold_layout.addLayout(threshold_right_col, 1)
        self.tabs.addTab(thresholds, "告警与时长")

        # --- persisted selections tab
        selections = QWidget(self)
        selection_layout = QVBoxLayout(selections)
        selection_layout.setContentsMargins(18, 16, 18, 16)
        selection_layout.setSpacing(12)
        self.selection_label = QLabel("", selections)
        self.selection_label.setObjectName("settingsSelectionLabel")
        self.selection_label.setWordWrap(True)
        self.selection_label.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.clear_selection_button = QPushButton(
            icons.icon("trash", "#c92a2a", 15), "清空选择记录", selections
        )
        self.clear_selection_button.setObjectName("clearSelectionsButton")
        set_variant(self.clear_selection_button, "danger")
        selection_layout.addWidget(self.selection_label, 1)
        clear_row = QHBoxLayout()
        clear_row.setContentsMargins(0, 0, 0, 0)
        clear_row.addWidget(self.clear_selection_button)
        clear_row.addStretch(1)
        selection_layout.addLayout(clear_row)
        self.tabs.addTab(selections, "已保存选择")

        root.addWidget(hline(self))
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(8)
        footer.addStretch(1)
        self.reload_button = QPushButton(
            icons.icon("refresh", COLORS["text_secondary"], 15), "重新加载", self
        )
        self.reload_button.setObjectName("settingsReloadButton")
        self.save_button = QPushButton(
            icons.icon("save", "#ffffff", 15), "保存设置", self
        )
        self.save_button.setObjectName("settingsSaveButton")
        set_variant(self.save_button, "primary")
        self.save_button.setMinimumHeight(32)
        footer.addWidget(self.reload_button)
        footer.addWidget(self.save_button)
        root.addLayout(footer)

        self._update_report_dir_label()

    def _spin(self, parent, name, maximum=100000):
        spin = QSpinBox(parent)
        spin.setObjectName(name)
        spin.setRange(0, maximum)
        spin.setValue(0)
        spin.setMaximumWidth(220)
        return spin

    def _connect_controls(self):
        self.save_button.clicked.connect(self.save)
        self.reload_button.clicked.connect(self.load)
        self.clear_selection_button.clicked.connect(self.clear_selections)

    def _set_all_collect_checks(self, checked):
        for check in self.collect_checks.values():
            check.setChecked(bool(checked))

    # ---------------------------------------------------------------- helpers

    def _set_status(self, text):
        text = str(text)
        set_status_pill(self.status_label, text, status_state(text))

    def _update_report_dir_label(self):
        report_dir = None
        if self._service is not None:
            core = getattr(self._service, "core", self._service)
            store = getattr(core, "store", None)
            if store is not None:
                report_dir = getattr(store, "report_dir", None)
        if not report_dir:
            from perfcattle.core.runtime_paths import report_dir as runtime_report_dir

            report_dir = str(runtime_report_dir())
        self.report_dir_label.setText(
            i18n.translate_text("报告目录: {}".format(report_dir))
        )

    def _defaults(self):
        defaults = dict(ApmSettingsCache.DEFAULTS)
        cache_defaults = getattr(self._settings_cache, "DEFAULTS", None)
        if isinstance(cache_defaults, dict):
            defaults.update(cache_defaults)
        return defaults

    def _load_settings_values(self):
        defaults = self._defaults()
        loaded = {}
        try:
            loaded = self._settings_cache.load()
        except Exception as exc:
            logger.warning("load desktop settings failed: %s", exc)
        settings = dict(defaults)
        if isinstance(loaded, dict):
            for key in list(settings):
                value = loaded.get(key)
                if value not in (None, "NaN"):
                    settings[key] = value
        return settings

    @staticmethod
    def _set_combo_data(combo, value, default_index=0):
        index = combo.findData(value)
        if index < 0:
            index = combo.findText(str(value if value is not None else ""))
        combo.setCurrentIndex(index if index >= 0 else default_index)

    def _apply_settings(self, settings):
        self._set_combo_data(self.language_combo, settings.get("language", "cn"))
        self._set_combo_data(self.platform_combo, settings.get("platform", "Android"))
        self.package_edit.setText(str(settings.get("defaultPackageName") or ""))
        self.process_edit.setText(str(settings.get("defaultProcessName") or ""))
        self.record_max_size_edit.setText(str(settings.get("recordMaxSize") or ""))
        self.record_max_fps_edit.setText(str(settings.get("recordMaxFps") or ""))
        self.record_video_bitrate_edit.setText(
            str(settings.get("recordVideoBitRate") or "")
        )
        self.record_no_audio_check.setChecked(
            _as_bool(settings.get("recordNoAudio", "1"))
        )
        for key, check in self.collect_checks.items():
            check.setChecked(_as_bool(settings.get(key, "0")))
        self.cpu_warning_spin.setValue(_as_int(settings.get("cpuWarning"), 0))
        self.mem_warning_spin.setValue(_as_int(settings.get("memWarning"), 0))
        self.fps_warning_spin.setValue(_as_int(settings.get("fpsWarning"), 0))
        self.gpu_warning_spin.setValue(_as_int(settings.get("gpuWarning"), 0))
        self.net_recv_warning_spin.setValue(
            _as_int(settings.get("netdataRecvWarning"), 0)
        )
        self.net_send_warning_spin.setValue(
            _as_int(settings.get("netdataSendWarning"), 0)
        )
        self.battery_warning_spin.setValue(
            _as_int(settings.get("betteryWarning"), 0)
        )
        self.duration_spin.setValue(_as_int(settings.get("duration"), 0))

    def _load_selections(self):
        data = {}
        try:
            loaded = self._selection_cache.load_all()
            if isinstance(loaded, dict):
                data = loaded
        except Exception as exc:
            logger.warning("load desktop selection cache failed: %s", exc)
        self.selections = data
        if not data:
            self.selection_label.setText(
                i18n.translate_text("暂无已保存选择")
            )
            return
        lines = []
        for platform in sorted(data.keys()):
            entry = data.get(platform)
            if not isinstance(entry, dict):
                continue
            last_device = entry.get("lastDevice") or "--"
            devices = entry.get("devices")
            devices = devices if isinstance(devices, dict) else {}
            packages = []
            for device, selection in devices.items():
                if not isinstance(selection, dict):
                    continue
                package = selection.get("packageName")
                if package:
                    packages.append("{}: {}".format(device, package))
            line = "{}: 最近设备 {}".format(platform, last_device)
            if packages:
                line += " · " + "; ".join(packages)
            lines.append(line)
        self.selection_label.setText("\n".join(lines) or "暂无已保存选择")

    # ---------------------------------------------------------------- public

    def load(self):
        self._apply_settings(self._load_settings_values())
        self._load_selections()
        self._set_status("已加载设置")
        return self.values()

    def values(self):
        values = {
            "language": self.language_combo.currentData() or "cn",
            "platform": self.platform_combo.currentText().strip() or "Android",
            "defaultPackageName": self.package_edit.text().strip(),
            "defaultProcessName": self.process_edit.text().strip(),
            "recordMaxSize": self.record_max_size_edit.text().strip(),
            "recordMaxFps": self.record_max_fps_edit.text().strip(),
            "recordVideoBitRate": self.record_video_bitrate_edit.text().strip(),
            "recordNoAudio": "1" if self.record_no_audio_check.isChecked() else "0",
            "cpuWarning": int(self.cpu_warning_spin.value()),
            "memWarning": int(self.mem_warning_spin.value()),
            "fpsWarning": int(self.fps_warning_spin.value()),
            "gpuWarning": int(self.gpu_warning_spin.value()),
            "netdataRecvWarning": int(self.net_recv_warning_spin.value()),
            "netdataSendWarning": int(self.net_send_warning_spin.value()),
            "betteryWarning": int(self.battery_warning_spin.value()),
            "duration": int(self.duration_spin.value()),
        }
        for key, check in self.collect_checks.items():
            values[key] = "1" if check.isChecked() else "0"
        return values

    def save(self):
        values = self.values()
        cache = self._settings_cache
        try:
            save = getattr(cache, "save", None)
            if callable(save):
                saved = save(dict(values))
            else:
                save_all = getattr(cache, "save_all", None)
                if not callable(save_all):
                    raise RuntimeError("设置缓存不支持保存")
                saved = save_all(dict(values))
        except Exception as exc:
            logger.exception("save desktop settings failed")
            self._set_status("保存失败: {}".format(exc))
            return False
        if isinstance(saved, dict):
            self._apply_settings(saved)
        self._set_status("设置已保存")
        self.settingsSaved.emit(values)
        return True

    def clear_selections(self):
        cache = self._selection_cache
        try:
            save_all = getattr(cache, "save_all", None)
            if not callable(save_all):
                raise RuntimeError("选择缓存不支持清空")
            save_all({})
        except Exception as exc:
            logger.exception("clear selection cache failed")
            self._set_status("清空失败: {}".format(exc))
            return False
        self._load_selections()
        self._set_status("选择记录已清空")
        return True
