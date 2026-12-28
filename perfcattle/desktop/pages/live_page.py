"""Live capture page: device selection, APM start/stop, metric cards and logs."""
from __future__ import annotations

import json
import threading

from logzero import logger
from PySide6.QtCore import QThreadPool, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from perfcattle.application.models import CaptureOptions, ReportData
from perfcattle.core.settings_cache import ApmSettingsCache
from perfcattle.desktop import i18n
from perfcattle.desktop import i18n, icons
from perfcattle.desktop.theme import (
    COLORS,
    Card,
    PageHeader,
    hline,
    section_header,
    set_status_pill,
    set_variant,
    status_state,
)
from perfcattle.desktop.widgets.capture_detail import CaptureDetail
from perfcattle.desktop.widgets.gpu_capture_detail import GpuCaptureDetail
from perfcattle.desktop.widgets.live_charts import LiveCharts
from perfcattle.desktop.widgets.log_panel import LogPanel
from perfcattle.desktop.widgets.logcat_panel import LogcatController, LogcatPanel
from perfcattle.desktop.widgets.metric_grid import METRIC_TITLES, MetricGrid
from perfcattle.desktop.widgets.searchable_combo import SearchableComboBox
from perfcattle.desktop.workers import ServiceWorker, format_exception
from perfcattle.unity.profiles import (
    default_areas as unity_default_areas,
)
from perfcattle.unity.profiles import (
    supported_areas as unity_supported_areas,
)

PLATFORMS = ("Android", "iOS")

#: (metric key, display title, unit, decimals, optional scale)
UNITY_TILES = (
    ("cpu_frame_ms", "CPU 帧耗时", "ms", 2),
    ("gpu_frame_ms", "GPU 帧耗时", "ms", 2),
    ("render_frame_ms", "渲染线程", "ms", 2),
    ("draw_calls", "Draw Calls", "", 0),
    ("setpass_calls", "SetPass Calls", "", 0),
    ("batches", "Batches", "", 0),
    ("triangles", "三角面", "k", 1, 0.001),
    ("vertices", "顶点数", "k", 1, 0.001),
    ("gc_alloc_kb", "GC Alloc/帧", "KB", 1),
    ("used_memory_mb", "Unity 已用内存", "MB", 1),
    ("gc_used_memory_mb", "Mono / GC 内存", "MB", 1),
    ("render_textures", "Render Textures", "", 0),
)

#: Settings key -> CaptureOptions metric name.
METRIC_SETTING_KEYS = (
    ("cpu", "collectCpu"),
    ("cpu_core", "collectCpuCore"),
    ("memory", "collectMemory"),
    ("memory_detail", "collectMemoryDetail"),
    ("fps", "collectFps"),
    ("gpu", "collectGpu"),
    ("gpu_stats", "collectGpuStats"),
    ("network", "collectNetwork"),
    ("battery", "collectBattery"),
    ("disk", "collectDisk"),
    ("file_io", "collectFileIO"),
    ("thermal", "collectThermal"),
    ("energy", "collectEnergy"),
)

UNITY_CONNECT_TIMEOUT_SECONDS = 15.0

#: Settings enabled by default (matches the original web UI switches).
DEFAULT_ENABLED_SETTING_KEYS = frozenset({
    "collectCpu",
    "collectMemory",
    "collectNetwork",
    "collectNetworkWifi",
    "collectFileIO",
    "collectFps",
    "collectFpsSurfaceView",
    "collectGpu",
    "collectGpuStats",
    "collectBattery",
    "collectMemoryDetail",
    "collectThermal",
    "collectCpuCore",
    "collectDisk",
})


def _effective_metric_toggles(settings):
    """Return ``{metric_name: enabled}`` derived from persisted settings."""
    return {
        metric: _setting_enabled(settings, key, key in DEFAULT_ENABLED_SETTING_KEYS)
        for metric, key in METRIC_SETTING_KEYS
    }


def _setting_enabled(settings, key, default=False):
    value = settings.get(key) if isinstance(settings, dict) else None
    if value is None or value == "":
        return bool(default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _format_unity_tile(defn, value):
    if value is None or isinstance(value, bool):
        return "--"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "--"
    if number != number or number in (float("inf"), float("-inf")):
        return "--"
    scale = defn[4] if len(defn) > 4 else 1.0
    number *= scale
    decimals = defn[3]
    if decimals <= 0:
        text = str(int(round(number)))
    else:
        text = ("{:.%df}" % decimals).format(number).rstrip("0").rstrip(".")
    unit = defn[2]
    return "{} {}".format(text, unit) if unit else text


class LivePage(QWidget):
    """Live collection page driven by a :class:`DesktopService` bridge.

    All service calls run on a worker thread; results arrive through Qt signals
    and are applied on the GUI thread. Facade events (metrics, errors,
    capture progress, report completion) are likewise delivered via the
    bridge's ``eventReceived`` signal.
    """

    openSettingsRequested = Signal()

    def __init__(self, service, parent=None):
        super().__init__(parent)
        self.setObjectName("livePage")
        self._service = service
        self._workers = set()
        self._closed = False
        self._event_connected = False
        self._events_enabled = True
        self._syncing = False
        self._start_in_flight = False
        self._stop_in_flight = False
        self._unity_in_flight = False
        self._devices_seq = 0
        self._devices_token = None
        self._packages_seq = 0
        self._packages_token = None
        self._processes_seq = 0
        self._processes_token = None
        self._active_package = ""
        self._active_process = ""
        self._launch_in_flight = False
        self._process_poll_attempts = 0
        self._process_poll_timer = QTimer(self)
        self._process_poll_timer.setInterval(2500)
        self._process_poll_timer.timeout.connect(self._poll_processes)
        self._unity_started_logged = False
        self._unity_terminal = False
        self._unity_failure_logged = False
        self._gpu_in_flight = False
        self._gpu_armed = False
        self._gpu_triggered = False
        self._gpu_trigger_in_flight = False
        self._gpu_detected_api = ""
        self._gpu_failure_logged = False
        self._gpu_cancel_event = None
        self._unified_in_flight = False
        self._unified_armed = False
        self._unified_triggered = False
        self._unified_trigger_in_flight = False
        self._unified_failure_logged = False
        self._unified_cancel_event = None
        self._unified_mode = "strict_single_step"
        self._unity_connected = False
        self._unity_target_key = None
        self._unity_recording = False
        self._unity_snapshot_running = False
        self._unity_arm_in_flight = False
        self._unity_stats_in_flight = False
        self._unity_deep_profiling = False
        self._unity_areas = None
        self._thresholds = {}
        self._pending_unity_request = False
        self._devices_auto_refreshed = False
        self._ios_deps_in_flight = False
        self._ios_deps_installing = False
        self._ios_deps_last_device = ""
        self._ios_deps_profile = ""
        self._ios_deps_state = "unknown"
        self._ios_deps_version = ""
        self._ios_process_rows = {}
        self._active_duration_ms = 0
        self._capture_dialogs = []
        self._duration_timer = QTimer(self)
        self._duration_timer.setSingleShot(True)
        self._duration_timer.timeout.connect(self._on_duration_elapsed)
        self._unity_stats_timer = QTimer(self)
        self._unity_stats_timer.setInterval(1000)
        self._unity_stats_timer.timeout.connect(self._poll_unity_stats)
        self._ios_deps_poll_timer = QTimer(self)
        self._ios_deps_poll_timer.setInterval(1500)
        self._ios_deps_poll_timer.timeout.connect(self._poll_ios_deps_status)
        self._logcat_command_in_flight = False

        self._build_ui()
        self._logcat_controller = LogcatController(self)
        self._logcat_controller.lineReceived.connect(self._on_logcat_line)
        self._logcat_controller.errorOccurred.connect(
            self._on_logcat_error
        )
        self._logcat_controller.finished.connect(self._on_logcat_finished)
        self._connect_controls()
        self._connect_service()
        self._apply_initial_platform()
        self._load_unity_settings()
        self._update_unity_controls()
        self._update_ios_deps_controls()
        self._update_logcat_controls()
        self._reset_gpu_mode_for_platform()
        self._update_gpu_controls()
        self._set_running(False)
        self._set_status("就绪")

    # ------------------------------------------------------------------- UI

    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea(self)
        scroll.setObjectName("liveScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        outer.addWidget(scroll)

        content = QWidget(scroll)
        content.setObjectName("liveContent")
        root = QVBoxLayout(content)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(14)

        header = PageHeader(
            "实时采集",
            "选择平台、设备与应用，一键开始 CPU / 内存 / FPS / GPU 实时性能采集",
            content,
        )
        self.status_label = QLabel("就绪", header)
        self.status_label.setObjectName("statusLabel")
        set_status_pill(self.status_label, "就绪", "idle")
        header.actions.addWidget(self.status_label)
        root.addWidget(header)

        # --- target selection card ------------------------------------------
        target_card = Card(content)
        target_card.setObjectName("liveControls")
        card_layout = target_card.layout()
        card_layout.addWidget(
            section_header(
                "采集目标",
                "支持 Android / iOS 真机，包名与进程均可搜索",
                parent=target_card,
            )
        )

        self.platform_combo = QComboBox(target_card)
        self.platform_combo.setObjectName("platformCombo")
        self.platform_combo.addItems(list(PLATFORMS))
        self.platform_combo.setFixedWidth(110)

        self.device_combo = QComboBox(target_card)
        self.device_combo.setObjectName("deviceCombo")
        self.device_combo.setMinimumWidth(220)

        self.refresh_button = QPushButton(
            icons.icon("refresh", COLORS["text_secondary"], 15), "刷新", target_card
        )
        self.refresh_button.setObjectName("refreshDevicesButton")
        self.refresh_button.setToolTip("重新扫描已连接的设备")

        self.launch_app_button = QPushButton(
            icons.icon("play", COLORS["primary"], 15), "启动应用", target_card
        )
        self.launch_app_button.setObjectName("launchAppButton")
        self.launch_app_button.setToolTip("在设备上启动所选应用并等待进程出现")

        self.package_combo = SearchableComboBox(
            target_card, "搜索或输入包名 / Bundle ID"
        )
        self.package_combo.setObjectName("packageCombo")
        self.package_combo.setMinimumWidth(240)
        self.package_refresh_button = QPushButton(
            icons.icon("refresh", COLORS["text_secondary"], 15),
            "刷新应用",
            target_card,
        )
        self.package_refresh_button.setObjectName("refreshPackagesButton")

        self.process_combo = SearchableComboBox(
            target_card, "默认主进程（可搜索 pid:进程名）"
        )
        self.process_combo.setObjectName("processCombo")
        self.process_combo.setMinimumWidth(220)
        self.process_edit = self.process_combo.lineEdit()
        if self.process_edit is not None:
            self.process_edit.setObjectName("processEdit")
        self.process_refresh_button = QPushButton(
            icons.icon("refresh", COLORS["text_secondary"], 15),
            "刷新进程",
            target_card,
        )
        self.process_refresh_button.setObjectName("refreshProcessesButton")
        self.process_status_label = QLabel("", target_card)
        self.process_status_label.setObjectName("processStatusLabel")
        self.process_status_label.setProperty("role", "muted")

        def field_label(text):
            label = QLabel(text, target_card)
            label.setProperty("role", "fieldLabel")
            return label

        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(8)
        row1.addWidget(field_label("平台"))
        row1.addWidget(self.platform_combo)
        row1.addSpacing(8)
        row1.addWidget(field_label("设备"))
        row1.addWidget(self.device_combo, 1)
        row1.addWidget(self.refresh_button)
        row1.addWidget(self.launch_app_button)
        card_layout.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(8)
        row2.addWidget(field_label("包名"))
        row2.addWidget(self.package_combo, 1)
        row2.addWidget(self.package_refresh_button)
        row2.addSpacing(8)
        row2.addWidget(field_label("进程"))
        row2.addWidget(self.process_combo, 1)
        row2.addWidget(self.process_refresh_button)
        card_layout.addLayout(row2)

        self.metrics_summary_label = QLabel("", target_card)
        self.metrics_summary_label.setObjectName("metricsSummaryLabel")
        self.metrics_summary_label.setProperty("role", "sectionSubtitle")
        self.metrics_config_button = QPushButton("配置指标", target_card)
        self.metrics_config_button.setObjectName("metricsConfigButton")
        set_variant(self.metrics_config_button, "link")
        self.metrics_config_button.setToolTip("打开设置页配置采集指标与告警阈值")
        self.metrics_config_button.clicked.connect(
            self.openSettingsRequested.emit
        )
        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(8)
        status_row.addWidget(self.process_status_label)
        status_row.addStretch(1)
        status_row.addWidget(self.metrics_summary_label)
        status_row.addWidget(self.metrics_config_button)
        card_layout.addLayout(status_row)

        self.ios_deps_container = QWidget(target_card)
        self.ios_deps_container.setObjectName("iosDepsRow")
        ios_deps_layout = QHBoxLayout(self.ios_deps_container)
        ios_deps_layout.setContentsMargins(0, 0, 0, 0)
        ios_deps_layout.setSpacing(8)
        self.ios_deps_label = QLabel("", self.ios_deps_container)
        self.ios_deps_label.setObjectName("iosDepsStatusLabel")
        self.ios_deps_label.setProperty("role", "sectionSubtitle")
        self.ios_deps_label.setWordWrap(True)
        self.ios_deps_button = QPushButton(
            "检查 iOS 依赖", self.ios_deps_container
        )
        self.ios_deps_button.setObjectName("iosDepsButton")
        self.ios_deps_button.setToolTip(
            "检查或安装 iOS 17+ 现代采集所需的隔离 Python 依赖环境"
        )
        self.ios_deps_button.clicked.connect(self._on_ios_deps_button_clicked)
        ios_deps_layout.addWidget(self.ios_deps_label, 1)
        ios_deps_layout.addWidget(self.ios_deps_button)
        self.ios_deps_container.setVisible(False)
        card_layout.addWidget(self.ios_deps_container)

        card_layout.addWidget(hline(target_card))

        self.start_button = QPushButton(
            icons.icon("play", "#ffffff", 16), "开始采集", target_card
        )
        self.start_button.setObjectName("startButton")
        set_variant(self.start_button, "primary")
        self.start_button.setMinimumHeight(34)
        self.stop_button = QPushButton(
            icons.icon("stop", "#c92a2a", 15), "停止采集", target_card
        )
        self.stop_button.setObjectName("stopButton")
        set_variant(self.stop_button, "danger")
        self.stop_button.setMinimumHeight(34)
        self.unity_button = QPushButton(
            icons.icon("unity", COLORS["text_secondary"], 15),
            "FrameDebugger 抓帧",
            content,
        )
        self.unity_button.setObjectName("unityFrameButton")
        self.unity_button.setMinimumHeight(30)

        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(8)
        action_row.addWidget(self.start_button)
        action_row.addWidget(self.stop_button)
        action_row.addStretch(1)
        hint = QLabel("停止采集后会自动归档报告", target_card)
        hint.setProperty("role", "sectionSubtitle")
        action_row.addWidget(hint)
        card_layout.addLayout(action_row)

        root.addWidget(target_card)

        # --- live metrics ----------------------------------------------------
        metrics_head = section_header(
            "实时指标",
            "采集进行时自动刷新，卡片按窗口宽度自适应排列",
            parent=content,
        )
        root.addWidget(metrics_head)
        self.metric_grid = MetricGrid(content)
        root.addWidget(self.metric_grid)

        charts_head = section_header(
            "实时曲线",
            "CPU / 内存 / FPS / GPU / 频率 / 带宽 / 温度等指标随时间变化",
            parent=content,
        )
        root.addWidget(charts_head)
        self.live_charts = LiveCharts(content)
        self.live_charts.setObjectName("liveCharts")
        root.addWidget(self.live_charts)

        # --- Unity Profiler / MemoryProfiler / FrameDebugger -----------------
        self.unity_card = Card(content)
        self.unity_card.setObjectName("liveUnityPanel")
        unity_layout = self.unity_card.layout()
        self.unity_status_label = QLabel("未连接", self.unity_card)
        self.unity_status_label.setObjectName("unityStatusLabel")
        set_status_pill(self.unity_status_label, "未连接", "idle")
        unity_layout.addWidget(
            section_header(
                "Unity Profiler",
                "Android Development Build · Protocol / Helper",
                right_widget=self.unity_status_label,
                parent=self.unity_card,
            )
        )

        self.unity_switch = QCheckBox("启用 Unity Profiler", self.unity_card)
        self.unity_switch.setObjectName("unityProfilerSwitch")
        self.unity_versions_label = QLabel(
            "支持 Unity 2022.2+（Protocol）/ 2019.3+（Helper）",
            self.unity_card,
        )
        self.unity_versions_label.setProperty("role", "sectionSubtitle")
        self.unity_options_button = QPushButton(
            icons.icon("settings", COLORS["text_secondary"], 15),
            "Profiler 模块",
            self.unity_card,
        )
        self.unity_options_button.setObjectName("unityOptionsButton")
        self.unity_helper_button = QPushButton(
            icons.icon("save", COLORS["text_secondary"], 15),
            "采集脚本",
            self.unity_card,
        )
        self.unity_helper_button.setObjectName("unityHelperButton")
        self.unity_helper_button.setToolTip(
            "下载可选的 Unity Helper 脚本 ZIP（Protocol 模式无需安装）"
        )
        self.unity_snapshot_button = QPushButton(
            icons.icon("monitor", COLORS["text_secondary"], 15),
            "MemoryProfiler 抓取",
            self.unity_card,
        )
        self.unity_snapshot_button.setObjectName("unitySnapshotButton")
        unity_row1 = QHBoxLayout()
        unity_row1.setContentsMargins(0, 0, 0, 0)
        unity_row1.setSpacing(8)
        unity_row1.addWidget(self.unity_switch)
        unity_row1.addWidget(self.unity_versions_label)
        unity_row1.addStretch(1)
        unity_row1.addWidget(self.unity_helper_button)
        unity_row1.addWidget(self.unity_options_button)
        unity_row1.addWidget(self.unity_snapshot_button)
        unity_layout.addLayout(unity_row1)

        def unity_label(text):
            label = QLabel(text, self.unity_card)
            label.setProperty("role", "fieldLabel")
            return label

        self.unity_frames_spin = QSpinBox(self.unity_card)
        self.unity_frames_spin.setObjectName("unityFramesSpin")
        self.unity_frames_spin.setRange(1, 10)
        self.unity_frames_spin.setValue(1)
        self.unity_frames_spin.setToolTip("FrameDebugger 抓取帧数（1-10）")
        unity_row2 = QHBoxLayout()
        unity_row2.setContentsMargins(0, 0, 0, 0)
        unity_row2.setSpacing(8)
        unity_row2.addWidget(unity_label("FrameDebugger 帧数"))
        unity_row2.addWidget(self.unity_frames_spin)
        unity_row2.addWidget(self.unity_button)
        unity_hint = QLabel(
            "抓取前请先连接 Unity；每帧可能需要 1-3 分钟，多帧连续抓取需 Protocol 模式",
            self.unity_card,
        )
        unity_hint.setProperty("role", "sectionSubtitle")
        unity_row2.addWidget(unity_hint, 1)
        unity_layout.addLayout(unity_row2)

        self.unity_stats_panel = QWidget(self.unity_card)
        self.unity_stats_panel.setObjectName("unityStatsPanel")
        stats_layout = QVBoxLayout(self.unity_stats_panel)
        stats_layout.setContentsMargins(0, 0, 0, 0)
        stats_layout.setSpacing(6)
        self.unity_panel_hint = QLabel(
            "打开开关连接 Unity 后显示实时游戏指标", self.unity_stats_panel
        )
        self.unity_panel_hint.setProperty("role", "sectionSubtitle")
        self.unity_panel_hint.setWordWrap(True)
        stats_layout.addWidget(self.unity_panel_hint)
        tiles_widget = QWidget(self.unity_stats_panel)
        tiles_grid = QGridLayout(tiles_widget)
        tiles_grid.setContentsMargins(0, 0, 0, 0)
        tiles_grid.setHorizontalSpacing(8)
        tiles_grid.setVerticalSpacing(8)
        self.unity_tile_labels = {}
        for index, defn in enumerate(UNITY_TILES):
            tile = QFrame(tiles_widget)
            tile.setObjectName("unityTile")
            tile_layout = QVBoxLayout(tile)
            tile_layout.setContentsMargins(10, 7, 10, 7)
            tile_layout.setSpacing(2)
            title = QLabel(defn[1], tile)
            title.setObjectName("unityTileTitle")
            value = QLabel("--", tile)
            value.setObjectName("unityTileValue")
            tile_layout.addWidget(title)
            tile_layout.addWidget(value)
            tiles_grid.addWidget(tile, index // 4, index % 4)
            self.unity_tile_labels[defn[0]] = value
        stats_layout.addWidget(tiles_widget)
        self.unity_stats_panel.setVisible(False)
        unity_layout.addWidget(self.unity_stats_panel)

        self.unity_captures_container = QWidget(self.unity_card)
        self.unity_captures_container.setObjectName("unityCapturesContainer")
        captures_layout = QVBoxLayout(self.unity_captures_container)
        captures_layout.setContentsMargins(0, 0, 0, 0)
        captures_layout.setSpacing(6)
        captures_layout.addWidget(hline(self.unity_captures_container))
        self.unity_captures_refresh_button = QPushButton(
            icons.icon("refresh", COLORS["text_secondary"], 15),
            "刷新",
            self.unity_captures_container,
        )
        self.unity_captures_refresh_button.setObjectName(
            "unityCapturesRefreshButton"
        )
        captures_layout.addWidget(
            section_header(
                "抓取记录",
                "MemoryProfiler 快照与 FrameDebugger 渲染帧，双击查看详情",
                right_widget=self.unity_captures_refresh_button,
                parent=self.unity_captures_container,
            )
        )
        self.unity_capture_list = QListWidget(self.unity_captures_container)
        self.unity_capture_list.setObjectName("unityCaptureList")
        self.unity_capture_list.setMaximumHeight(120)
        self.unity_capture_list.setWordWrap(True)
        self.unity_capture_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarAlwaysOff
        )
        self.unity_capture_empty_label = QLabel(
            "暂无抓取记录；连接 Unity 后可抓取内存快照或渲染帧",
            self.unity_captures_container,
        )
        self.unity_capture_empty_label.setObjectName("unityCaptureEmpty")
        captures_layout.addWidget(self.unity_capture_list)
        captures_layout.addWidget(self.unity_capture_empty_label)
        unity_layout.addWidget(self.unity_captures_container)
        root.addWidget(self.unity_card)

        # --- GPU capture card -----------------------------------------------
        gpu_panel = Card(content)
        gpu_panel.setObjectName("liveGpuPanel")
        gpu_layout = gpu_panel.layout()
        self.gpu_attach_last_check = QCheckBox(
            "空闲时归入最近报告", gpu_panel
        )
        self.gpu_attach_last_check.setObjectName("gpuAttachLastCheck")
        self.gpu_attach_last_check.setChecked(True)
        self.gpu_attach_last_check.setToolTip(
            "APM 采集运行时 GPU 抓帧会合并入当前报告；空闲时勾选则归入最近一次报告，取消勾选则创建独立的 GPU 报告"
        )
        gpu_layout.addWidget(
            section_header(
                "GPU 抓帧",
                "抓取 Android Vulkan / GLES 或本地 D3D11 / D3D12 帧数据",
                right_widget=self.gpu_attach_last_check,
                parent=gpu_panel,
            )
        )

        self.gpu_hint_label = QLabel("", gpu_panel)
        self.gpu_hint_label.setObjectName("gpuHintLabel")
        self.gpu_hint_label.setProperty("role", "fieldLabel")
        self.gpu_hint_label.setWordWrap(True)
        gpu_layout.addWidget(self.gpu_hint_label)

        def gpu_label(text):
            label = QLabel(text, gpu_panel)
            label.setProperty("role", "fieldLabel")
            return label

        self.gpu_mode_combo = QComboBox(gpu_panel)
        self.gpu_mode_combo.setObjectName("gpuModeCombo")
        self.gpu_mode_combo.addItem("当前 Android 应用", "android")
        self.gpu_mode_combo.addItem("Windows 本地程序", "desktop")
        self.gpu_mode_combo.setToolTip(
            "当前 Android 应用沿用上方选择的设备与包名，自动解析 Activity 并重启应用抓帧；Windows 程序抓取本地 D3D11 / D3D12 进程"
        )
        gpu_row0 = QHBoxLayout()
        gpu_row0.setContentsMargins(0, 0, 0, 0)
        gpu_row0.setSpacing(8)
        gpu_row0.addWidget(gpu_label("抓帧目标"))
        gpu_row0.addWidget(self.gpu_mode_combo)
        gpu_row0.addStretch(1)
        gpu_layout.addLayout(gpu_row0)

        # Android target row (reuses device/package selected above).
        self.gpu_android_row_widget = QWidget(gpu_panel)
        self.gpu_android_row_widget.setObjectName("gpuAndroidRow")
        android_layout = QVBoxLayout(self.gpu_android_row_widget)
        android_layout.setContentsMargins(0, 0, 0, 0)
        android_layout.setSpacing(8)
        android_target_row = QHBoxLayout()
        android_target_row.setContentsMargins(0, 0, 0, 0)
        android_target_row.setSpacing(8)
        android_target_row.addWidget(gpu_label("当前应用"))
        self.gpu_android_target_label = QLabel(
            "请先在上方选择 Android 设备与包名", self.gpu_android_row_widget
        )
        self.gpu_android_target_label.setObjectName("gpuAndroidTargetLabel")
        self.gpu_android_target_label.setWordWrap(True)
        android_target_row.addWidget(self.gpu_android_target_label, 1)
        android_layout.addLayout(android_target_row)
        android_options_row = QHBoxLayout()
        android_options_row.setContentsMargins(0, 0, 0, 0)
        android_options_row.setSpacing(8)
        android_options_row.addWidget(gpu_label("API"))
        self.gpu_api_combo = QComboBox(self.gpu_android_row_widget)
        self.gpu_api_combo.setObjectName("gpuApiCombo")
        self.gpu_api_combo.addItem("自动检测（推荐）", "auto")
        self.gpu_api_combo.addItem("Vulkan", "vulkan")
        self.gpu_api_combo.addItem("GLES / EGL", "gles")
        self.gpu_api_combo.setToolTip(
            "默认根据正在运行的游戏进程自动识别 Vulkan / GLES；也可以手动指定，需与游戏实际使用的图形 API 一致"
        )
        android_options_row.addWidget(self.gpu_api_combo)
        android_options_row.addSpacing(8)
        android_options_row.addWidget(gpu_label("状态"))
        self.gpu_android_state_label = QLabel("未准备", self.gpu_android_row_widget)
        self.gpu_android_state_label.setObjectName("gpuAndroidStateLabel")
        self.gpu_android_state_label.setProperty("status", "idle")
        android_options_row.addWidget(self.gpu_android_state_label)
        android_options_row.addSpacing(8)
        self.gpu_timing_check = QCheckBox("逐Draw GPU计时", self.gpu_android_row_widget)
        self.gpu_timing_check.setObjectName("gpuTimingCheck")
        self.gpu_timing_check.setToolTip(
            "用 GL_EXT_disjoint_timer_query 记录每个 draw 的 GPU 执行时间（抓帧结果里出现 GPU 耗时列和最慢 draw 排名）。"
            "需要应用使用 GLES 且驱动支持；每帧数百个 draw 时开销很小，默认关闭"
        )
        android_options_row.addWidget(self.gpu_timing_check)
        android_options_row.addStretch(1)
        android_layout.addLayout(android_options_row)
        gpu_layout.addWidget(self.gpu_android_row_widget)

        # Windows local executable row.
        self.gpu_desktop_row_widget = QWidget(gpu_panel)
        self.gpu_desktop_row_widget.setObjectName("gpuDesktopRow")
        desktop_row = QHBoxLayout(self.gpu_desktop_row_widget)
        desktop_row.setContentsMargins(0, 0, 0, 0)
        desktop_row.setSpacing(8)
        self.gpu_exe_edit = QLineEdit(self.gpu_desktop_row_widget)
        self.gpu_exe_edit.setObjectName("gpuExeEdit")
        self.gpu_exe_edit.setPlaceholderText("目标程序路径 (.exe)")
        self.gpu_browse_button = QPushButton(
            icons.icon("folder", COLORS["text_secondary"], 15),
            "浏览",
            self.gpu_desktop_row_widget,
        )
        self.gpu_browse_button.setObjectName("gpuBrowseButton")
        self.gpu_args_edit = QLineEdit(self.gpu_desktop_row_widget)
        self.gpu_args_edit.setObjectName("gpuArgsEdit")
        self.gpu_args_edit.setPlaceholderText("启动参数 (可选)")
        desktop_row.addWidget(gpu_label("GPU 目标"))
        desktop_row.addWidget(self.gpu_exe_edit, 2)
        desktop_row.addWidget(self.gpu_browse_button)
        desktop_row.addSpacing(8)
        desktop_row.addWidget(gpu_label("参数"))
        desktop_row.addWidget(self.gpu_args_edit, 1)
        gpu_layout.addWidget(self.gpu_desktop_row_widget)

        self.gpu_frames_spin = QSpinBox(gpu_panel)
        self.gpu_frames_spin.setObjectName("gpuFramesSpin")
        self.gpu_frames_spin.setRange(1, 120)
        self.gpu_frames_spin.setValue(1)
        self.gpu_timeout_spin = QDoubleSpinBox(gpu_panel)
        self.gpu_timeout_spin.setObjectName("gpuTimeoutSpin")
        self.gpu_timeout_spin.setRange(0.1, 300.0)
        self.gpu_timeout_spin.setDecimals(1)
        self.gpu_timeout_spin.setSingleStep(0.5)
        self.gpu_timeout_spin.setValue(15.0)
        self.gpu_timeout_spin.setSuffix(" s")
        self.gpu_capture_button = QPushButton(
            icons.icon("gpu", COLORS["text_secondary"], 15), "GPU 抓帧", gpu_panel
        )
        self.gpu_capture_button.setObjectName("gpuCaptureButton")
        self.gpu_capture_button.setMinimumHeight(32)
        self.gpu_trigger_button = QPushButton("② 抓取当前帧", gpu_panel)
        self.gpu_trigger_button.setObjectName("gpuTriggerButton")
        self.gpu_trigger_button.setMinimumHeight(32)
        self.gpu_trigger_button.setEnabled(False)
        self.gpu_trigger_button.setToolTip(
            "应用重启完成并进入目标画面后点击，抓取当前显示的这一帧"
        )
        self.gpu_cancel_button = QPushButton("取消抓帧", gpu_panel)
        self.gpu_cancel_button.setObjectName("gpuCancelButton")
        set_variant(self.gpu_cancel_button, "danger")
        self.gpu_cancel_button.setEnabled(False)

        self.unified_capture_button = QPushButton(
            "① 重启应用并准备综合抓帧", gpu_panel
        )
        self.unified_capture_button.setObjectName("unifiedCaptureButton")
        self.unified_capture_button.setMinimumHeight(32)
        self.unified_capture_button.setToolTip(
            "严格同帧综合抓帧（需要 Unity Helper）：在同一帧同时抓取 "
            "FrameDebugger 与 GLES/Vulkan"
        )
        self.unified_trigger_button = QPushButton("② 综合抓取当前帧", gpu_panel)
        self.unified_trigger_button.setObjectName("unifiedTriggerButton")
        self.unified_trigger_button.setMinimumHeight(32)
        self.unified_trigger_button.setEnabled(False)
        self.unified_trigger_button.setToolTip(
            "应用重启完成并进入目标画面后点击，仅抓取当前这一帧"
        )
        self.unified_hint_label = gpu_label(
            "严格综合帧: 需要已接入 PerfCattle Helper 的应用；仅支持单帧"
        )

        self.gpu_timeout_label = gpu_label("超时")
        self.gpu_frames_label = gpu_label("帧数")
        gpu_row2 = QHBoxLayout()
        gpu_row2.setContentsMargins(0, 0, 0, 0)
        gpu_row2.setSpacing(8)
        gpu_row2.addWidget(self.gpu_frames_label)
        gpu_row2.addWidget(self.gpu_frames_spin)
        gpu_row2.addSpacing(8)
        gpu_row2.addWidget(self.gpu_timeout_label)
        gpu_row2.addWidget(self.gpu_timeout_spin)
        gpu_row2.addSpacing(8)
        gpu_row2.addWidget(self.gpu_capture_button)
        gpu_row2.addWidget(self.gpu_trigger_button)
        gpu_row2.addWidget(self.gpu_cancel_button)
        gpu_row2.addStretch(1)
        gpu_layout.addLayout(gpu_row2)

        unified_row = QHBoxLayout()
        unified_row.setContentsMargins(0, 0, 0, 0)
        unified_row.setSpacing(8)
        unified_row.addWidget(self.unified_capture_button)
        unified_row.addWidget(self.unified_trigger_button)
        unified_row.addWidget(self.unified_hint_label, 1)
        gpu_layout.addLayout(unified_row)

        self.gpu_detail = GpuCaptureDetail(gpu_panel)
        self.gpu_detail.setObjectName("liveGpuDetail")
        self.gpu_detail.setHidden(True)
        gpu_layout.addWidget(self.gpu_detail)
        root.addWidget(gpu_panel)

        # --- runtime log -----------------------------------------------------
        self.log_panel = LogPanel(content)
        self.log_panel.setMinimumHeight(190)
        root.addWidget(self.log_panel)

        # --- Android logcat --------------------------------------------------
        self.logcat_panel = LogcatPanel(content)
        self.logcat_panel.setMinimumHeight(190)
        root.addWidget(self.logcat_panel)

        scroll.setWidget(content)

    def _connect_controls(self):
        self.refresh_button.clicked.connect(self.refresh_devices)
        self.start_button.clicked.connect(self.start_capture)
        self.stop_button.clicked.connect(self.stop_capture)
        self.unity_button.clicked.connect(self.capture_unity_frame)
        self.unity_switch.toggled.connect(self._on_unity_switch_toggled)
        self.unity_options_button.clicked.connect(self._open_unity_options)
        self.unity_helper_button.clicked.connect(self._download_unity_helper)
        self.unity_snapshot_button.clicked.connect(self._unity_snapshot)
        self.unity_captures_refresh_button.clicked.connect(
            self._refresh_unity_captures
        )
        self.unity_capture_list.itemDoubleClicked.connect(
            self._open_unity_capture_item
        )
        self.logcat_panel.startRequested.connect(self._start_logcat)
        self.logcat_panel.stopRequested.connect(self._stop_logcat)
        self.gpu_mode_combo.currentIndexChanged.connect(
            self._on_gpu_mode_changed
        )
        self.gpu_browse_button.clicked.connect(self.browse_gpu_exe)
        self.gpu_capture_button.clicked.connect(self.gpu_capture)
        self.gpu_trigger_button.clicked.connect(self.gpu_trigger_capture)
        self.gpu_cancel_button.clicked.connect(self.cancel_gpu_capture)
        self.unified_capture_button.clicked.connect(self.unified_capture)
        self.unified_trigger_button.clicked.connect(
            self.unified_trigger_capture
        )
        self.device_combo.currentIndexChanged.connect(self._on_device_changed)
        self.platform_combo.currentTextChanged.connect(self._on_platform_changed)
        self.package_refresh_button.clicked.connect(self.refresh_packages)
        self.launch_app_button.clicked.connect(self.launch_selected_app)
        self.process_refresh_button.clicked.connect(self.refresh_processes)
        self.package_combo.activated.connect(self._on_package_activated)
        if self.package_combo.lineEdit() is not None:
            self.package_combo.lineEdit().editingFinished.connect(
                self._on_package_editing_finished
            )
        package_completer = self.package_combo.completer()
        if package_completer is not None:
            package_completer.activated[str].connect(
                self._on_package_completer_activated
            )
        self.process_combo.activated.connect(self._on_process_activated)
        if self.process_combo.lineEdit() is not None:
            self.process_combo.lineEdit().editingFinished.connect(
                self._on_process_editing_finished
            )
        process_completer = self.process_combo.completer()
        if process_completer is not None:
            process_completer.activated[str].connect(
                self._on_process_completer_activated
            )

    def _connect_service(self):
        signal = getattr(self._service, "eventReceived", None)
        if signal is None:
            return
        try:
            signal.connect(self._on_event)
            self._event_connected = True
        except Exception:
            logger.exception("failed to connect LivePage events")

    def disconnect_events(self):
        """Stop listening to bridge events (called on close/shutdown)."""
        self._events_enabled = False
        if not self._event_connected:
            return
        self._event_connected = False
        try:
            self._service.eventReceived.disconnect(self._on_event)
        except (RuntimeError, TypeError, AttributeError):
            pass

    # ------------------------------------------------------ settings / unity

    def _service_supports(self, method):
        """True when the bridge (and its real core) exposes ``method``."""
        fn = getattr(self._service, method, None)
        if not callable(fn):
            return False
        core = getattr(self._service, "core", None)
        if core is None:
            return True
        return callable(getattr(core, method, None))

    def _unity_capable(self):
        return self._service_supports(
            "unity_arm"
        ) or self._service_supports("unity_start")

    def _read_settings(self):
        try:
            settings = ApmSettingsCache.load() or {}
        except Exception:
            logger.debug("failed to load APM settings", exc_info=True)
            settings = {}
        return settings if isinstance(settings, dict) else {}

    def _capture_options_from_settings(
        self, settings, platform, device, package, process
    ):
        metrics = _effective_metric_toggles(settings)
        options = CaptureOptions(
            platform=platform,
            device=device,
            package=package,
            process=process,
            metrics=metrics,
            wifi=_setting_enabled(settings, "collectNetworkWifi", True),
            surfaceview=_setting_enabled(
                settings, "collectFpsSurfaceView", True
            ),
            record=_setting_enabled(settings, "collectRecordScreen", False),
            thermal=_setting_enabled(settings, "collectThermal", False),
            record_options={
                "record_max_size": settings.get("recordMaxSize") or "720",
                "record_max_fps": settings.get("recordMaxFps") or "60",
                "record_video_bit_rate": settings.get("recordVideoBitRate")
                or "4M",
                "record_no_audio": settings.get("recordNoAudio", "1"),
            },
        )
        if platform == "iOS":
            options.process_start = str(
                (self._ios_process_rows.get(process) or {}).get("start") or ""
            )
        return options

    @staticmethod
    def _duration_ms_from_settings(settings):
        try:
            minutes = float(settings.get("duration") or 0)
        except (TypeError, ValueError):
            minutes = 0.0
        if minutes <= 0 or minutes != minutes:
            return 0
        return int(minutes * 60 * 1000)

    def _load_unity_settings(self):
        settings = self._read_settings()
        self._load_thresholds(settings)
        self._update_metrics_summary(settings)
        self._unity_deep_profiling = _setting_enabled(
            settings, "unityDeepProfiling", False
        )
        raw_areas = settings.get("unityAreas")
        areas = None
        if isinstance(raw_areas, str) and raw_areas.strip():
            try:
                parsed = json.loads(raw_areas)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, list):
                areas = [str(item) for item in parsed if str(item).strip()]
        elif isinstance(raw_areas, list):
            areas = [str(item) for item in raw_areas if str(item).strip()]
        if areas is None:
            # Unconfigured settings mean "all default modules checked", matching
            # the web UI. Sending None would leave the player's own category set
            # (often missing profiler counters) and the live panel stays empty.
            areas = list(unity_default_areas())
        self._unity_areas = areas
        enabled = _setting_enabled(settings, "collectUnity", False)
        blocked = self.unity_switch.blockSignals(True)
        try:
            self.unity_switch.setChecked(enabled)
        finally:
            self.unity_switch.blockSignals(blocked)

    def _save_unity_settings(self, enabled=None):
        values = {
            "unityDeepProfiling": "1" if self._unity_deep_profiling else "0",
            "unityAreas": json.dumps(
                self._unity_areas, ensure_ascii=False
            )
            if self._unity_areas is not None
            else "",
        }
        if enabled is not None:
            values["collectUnity"] = "1" if enabled else "0"
        try:
            ApmSettingsCache.save(values)
        except Exception:
            logger.debug("failed to save Unity settings", exc_info=True)

    def _set_unity_status(self, text, state="idle"):
        set_status_pill(self.unity_status_label, text, state)

    def _set_unity_hint(self, text):
        self.unity_panel_hint.setText(i18n.translate_text(str(text or "")))

    def _load_thresholds(self, settings):
        result = {}
        for key, name in (
            ("cpuWarning", "cpu"),
            ("memWarning", "memory"),
            ("fpsWarning", "fps"),
            ("gpuWarning", "gpu"),
            ("netdataRecvWarning", "network_recv"),
            ("netdataSendWarning", "network_send"),
            ("betteryWarning", "battery"),
        ):
            try:
                value = int(float(settings.get(key) or 0))
            except (TypeError, ValueError):
                value = 0
            result[name] = max(0, value)
        self._thresholds = result

    def _update_metrics_summary(self, settings):
        toggles = _effective_metric_toggles(settings)
        titles = [
            i18n.translate_text(METRIC_TITLES.get(metric, metric))
            for metric, enabled in toggles.items()
            if enabled
        ]
        if _setting_enabled(settings, "collectUnity", False):
            titles.append(i18n.tr("Unity", "Unity"))
        text = (
            "将采集: {}".format(" / ".join(titles))
            if titles
            else "未启用任何采集指标"
        )
        text = i18n.translate_text(text)
        self.metrics_summary_label.setText(text)
        self.metrics_summary_label.setToolTip(text)

    @staticmethod
    def _value_number(value):
        if value is None or isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if number != number or number in (float("inf"), float("-inf")):
            return None
        return number

    def _apply_metric_threshold(self, name, payload):
        card = self.metric_grid.card(name)
        if card is None:
            return
        values = payload.get("values") if isinstance(payload, dict) else None
        values = values if isinstance(values, dict) else (
            payload if isinstance(payload, dict) else {}
        )
        limits = self._thresholds or {}
        warning = False
        text = ""
        if name == "cpu":
            limit = limits.get("cpu", 0)
            value = self._value_number(values.get("appCpuRate"))
            if limit > 0 and value is not None and value >= limit:
                warning = True
                text = "CPU 使用率 {}% 超过告警阈值 {}%".format(
                    self._format_threshold(value), limit
                )
        elif name == "memory":
            limit = limits.get("memory", 0)
            value = self._value_number(values.get("totalPass"))
            if limit > 0 and value is not None and value >= limit:
                warning = True
                text = "内存 {} MB 超过告警阈值 {} MB".format(
                    self._format_threshold(value), limit
                )
        elif name == "fps":
            limit = limits.get("fps", 0)
            value = self._value_number(values.get("fps"))
            if limit > 0 and value is not None and value > 0 and value <= limit:
                warning = True
                text = "FPS {} 低于告警阈值 {}".format(
                    self._format_threshold(value), limit
                )
        elif name == "gpu":
            limit = limits.get("gpu", 0)
            value = self._value_number(values.get("gpu"))
            if limit > 0 and value is not None and value >= limit:
                warning = True
                text = "GPU 使用率 {}% 超过告警阈值 {}%".format(
                    self._format_threshold(value), limit
                )
        elif name == "network":
            recv_limit = limits.get("network_recv", 0)
            send_limit = limits.get("network_send", 0)
            down = self._value_number(values.get("downflow"))
            up = self._value_number(values.get("upflow"))
            parts = []
            if recv_limit > 0 and down is not None and down >= recv_limit:
                parts.append(
                    "下行 {} KB 超过阈值 {} KB".format(
                        self._format_threshold(down), recv_limit
                    )
                )
            if send_limit > 0 and up is not None and up >= send_limit:
                parts.append(
                    "上行 {} KB 超过阈值 {} KB".format(
                        self._format_threshold(up), send_limit
                    )
                )
            if parts:
                warning = True
                text = "网络流量告警: {}".format("；".join(parts))
        elif name == "battery":
            limit = limits.get("battery", 0)
            value = self._value_number(values.get("level"))
            if limit > 0 and value is not None and value <= limit:
                warning = True
                text = "电量 {}% 低于告警阈值 {}%".format(
                    self._format_threshold(value), limit
                )
        card.set_warning(warning, text)

    @staticmethod
    def _format_threshold(value):
        if abs(value - round(value)) < 1e-9:
            return str(int(round(value)))
        return "{:.1f}".format(value)

    def _update_unity_controls(self):
        android = self.current_platform() == "Android"
        if hasattr(self, "unity_card"):
            self.unity_card.setVisible(android)
        capable = self._unity_capable()
        connected = bool(self._unity_connected)
        self.unity_switch.setEnabled(android)
        self.unity_options_button.setEnabled(android)
        self.unity_helper_button.setEnabled(
            android and self._service_supports("export_unity_helper")
        )
        self.unity_snapshot_button.setEnabled(
            android
            and self._service_supports("unity_snapshot")
            and connected
            and not self._unity_snapshot_running
        )
        self.unity_button.setEnabled(
            android
            and (connected if capable else True)
            and not self._unity_in_flight
        )
        self.unity_captures_refresh_button.setEnabled(
            android and self._service_supports("list_unity_captures")
        )
        if not android:
            self.unity_stats_panel.setVisible(False)
        self._update_unity_capture_empty()

    def _update_unity_capture_empty(self):
        empty = self.unity_capture_list.count() == 0
        self.unity_capture_list.setVisible(not empty)
        self.unity_capture_empty_label.setVisible(empty)
        if hasattr(self, "unity_captures_container"):
            visible = (
                self.current_platform() == "Android"
                and (self.unity_switch.isChecked() or not empty)
            )
            self.unity_captures_container.setVisible(visible)

    def _update_ios_deps_controls(self):
        ios = self.current_platform() == "iOS"
        if hasattr(self, "ios_deps_container"):
            self.ios_deps_container.setVisible(ios)
        if not ios:
            try:
                self._ios_deps_poll_timer.stop()
            except Exception:
                pass
            return
        capable = self._service_supports("ios_dependencies_check")
        self.ios_deps_button.setEnabled(
            capable
            and not self._ios_deps_in_flight
            and not self._ios_deps_installing
        )
        if not capable:
            self.ios_deps_label.setText("当前服务不支持检查 iOS 依赖")
        elif not self.ios_deps_label.text():
            self.ios_deps_label.setText("尚未检查 iOS 采集依赖")

    def _start_unity_stats_timer(self):
        if (
            self.current_platform() != "Android"
            or not self._service_supports("unity_stats")
        ):
            return
        if not self._unity_stats_timer.isActive():
            self._unity_stats_timer.start()

    def _stop_unity_stats_timer(self):
        try:
            self._unity_stats_timer.stop()
        except Exception:
            pass
        self._unity_stats_in_flight = False

    def _auto_refresh_devices(self):
        if self._closed or self._service_closed():
            return
        if self.device_combo.count() == 0:
            self.refresh_devices()

    def _apply_initial_platform(self):
        settings = self._read_settings()
        platform = str(settings.get("platform") or "Android").strip()
        if platform not in PLATFORMS or platform == self.current_platform():
            return
        blocked = self.platform_combo.blockSignals(True)
        try:
            self.platform_combo.setCurrentText(platform)
        finally:
            self.platform_combo.blockSignals(blocked)

    def apply_saved_settings(self, _values=None):
        """Reload settings saved from the Settings page into the live page."""
        if self._closed:
            return
        settings = self._read_settings()
        self._load_thresholds(settings)
        self._update_metrics_summary(settings)
        target_platform = str(settings.get("platform") or "").strip()
        if (
            target_platform in PLATFORMS
            and target_platform != self.current_platform()
            and not self._service_is_active()
        ):
            self.platform_combo.setCurrentText(target_platform)
        old_checked = bool(self.unity_switch.isChecked())
        new_enabled = _setting_enabled(settings, "collectUnity", False)
        self._load_unity_settings()
        if new_enabled != old_checked:
            self._on_unity_switch_toggled(new_enabled)
        else:
            self._update_unity_controls()

    def retranslate(self):
        self._update_metrics_summary(self._read_settings())
        self._update_gpu_controls()

    def showEvent(self, event):  # noqa: N802 - Qt override
        super().showEvent(event)
        if not self._closed:
            self._load_unity_settings()
            self._update_unity_controls()
            self._update_ios_deps_controls()
            self._update_gpu_controls()
            if not self._devices_auto_refreshed and self.device_combo.count() == 0:
                if self._service_supports("list_devices"):
                    self._devices_auto_refreshed = True
                    QTimer.singleShot(0, self._auto_refresh_devices)
            if self.current_platform() == "iOS":
                self._maybe_check_ios_dependencies()
            if self.unity_switch.isChecked() and self._unity_capable():
                self._start_unity_stats_timer()
                self._maybe_arm_unity()
            self._refresh_unity_captures()

    # ------------------------------------------------------------- selection

    def current_platform(self):
        return self.platform_combo.currentText().strip() or "Android"

    def current_device(self):
        data = self.device_combo.currentData()
        if data is not None and str(data).strip():
            return str(data).strip()
        return self.device_combo.currentText().strip()

    def selected_package(self):
        return self.package_combo.currentText().strip()

    def selected_process(self):
        text = self.process_combo.currentText().strip()
        return text or None

    # --------------------------------------------------------------- workers

    def _pool(self):
        pool = getattr(self._service, "worker_pool", None)
        if pool is None:
            pool = QThreadPool.globalInstance()
        return pool

    def _service_closed(self):
        try:
            return bool(getattr(self._service, "is_closed", False))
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

    # ---------------------------------------------------------------- status

    def _set_status(self, text):
        text = str(text)
        set_status_pill(self.status_label, text, status_state(text))

    def _log(self, message):
        self.log_panel.append(i18n.translate_text(str(message)))

    def _service_is_active(self):
        try:
            active = getattr(self._service, "is_active", None)
            if active is not None:
                return bool(active)
        except Exception:
            pass
        core = getattr(self._service, "core", None)
        try:
            return bool(getattr(core, "is_running", False)) or bool(
                getattr(core, "is_stopping", False)
            )
        except Exception:
            return False

    def _set_running(self, running):
        self.start_button.setEnabled(not running)
        self.stop_button.setEnabled(bool(running))

    # --------------------------------------------------------- device/package

    @staticmethod
    def _field(obj, name, default=""):
        if obj is None:
            return default
        if isinstance(obj, dict):
            value = obj.get(name, default)
        else:
            value = getattr(obj, name, default)
        return default if value is None else value

    def _device_entries(self, devices):
        entries = []
        for device in devices or []:
            if isinstance(device, str):
                device_id = device.strip()
                label = device_id
            else:
                device_id = str(self._field(device, "device_id", "")).strip()
                display = str(
                    self._field(device, "display_name", "")
                    or self._field(device, "name", "")
                ).strip()
                if not device_id:
                    device_id = display
                label = display or device_id
                if label != device_id and device_id not in label:
                    label = "{} ({})".format(label, device_id)
            if device_id:
                entries.append((device_id, label or device_id))
        return entries

    # ---------------------------------------------------- selection/cache helpers

    def _cache_available(self):
        return callable(getattr(self._service, "load_selection", None)) and callable(
            getattr(self._service, "save_selection", None)
        )

    def _read_selection_cache(self):
        if not self._cache_available():
            return {}
        try:
            data = self._service.load_selection()
        except Exception:
            logger.debug("failed to load APM selection cache", exc_info=True)
            return {}
        return data if isinstance(data, dict) else {}

    def _default_selection(self):
        if not self._cache_available():
            return {}
        try:
            settings = ApmSettingsCache.load() or {}
        except Exception:
            return {}
        return settings if isinstance(settings, dict) else {}

    def _saved_target(self, platform, device):
        """Saved (or default) package/process for a device, like the web UI."""
        cache = self._read_selection_cache()
        platform_cache = cache.get(platform) if isinstance(cache, dict) else None
        devices = (
            platform_cache.get("devices")
            if isinstance(platform_cache, dict)
            else None
        )
        entry = devices.get(device) if isinstance(devices, dict) else None
        package = ""
        process = ""
        if isinstance(entry, dict):
            package = str(entry.get("packageName") or "").strip()
            process = str(entry.get("processName") or "").strip()
            if platform == "iOS":
                ios_targets = entry.get("iosTargets")
                if isinstance(ios_targets, dict) and ios_targets.get("process"):
                    process = str(ios_targets.get("process") or "").strip()
        if not package:
            defaults = self._default_selection()
            package = str(defaults.get("defaultPackageName") or "").strip()
            if not process:
                process = str(defaults.get("defaultProcessName") or "").strip()
        return package, process

    def _last_device(self, platform):
        cache = self._read_selection_cache()
        platform_cache = cache.get(platform) if isinstance(cache, dict) else None
        if isinstance(platform_cache, dict):
            return str(platform_cache.get("lastDevice") or "").strip()
        return ""

    def _remember_selection(self, package=None, process=None):
        if not self._cache_available():
            return
        platform = self.current_platform()
        device = self.current_device()
        if not platform or not device:
            return
        process_value = process
        ios_targets = None
        if platform == "iOS" and process not in (None, ""):
            text = str(process).strip()
            prefix, separator, name = text.partition(":")
            process_value = (
                name if separator and prefix.isascii() and prefix.isdecimal()
                else text
            )
            ios_targets = {"process": process_value, "network_process": ""}
        try:
            kwargs = {
                "package_name": package,
                "process_name": process_value,
            }
            if ios_targets is not None:
                kwargs["ios_targets"] = ios_targets
            self._service.save_selection(platform, device, **kwargs)
        except Exception:
            logger.debug("failed to save APM selection", exc_info=True)

    def refresh_devices(self):
        """Fetch connected devices (off the GUI thread) and load packages."""
        if self._reject_if_closed():
            return
        platform = self.current_platform()
        self._devices_seq += 1
        token = (self._devices_seq, platform)
        self._devices_token = token
        service = self._service
        self._log("刷新设备: {}".format(platform))
        self._set_status("正在获取设备…")

        def task():
            try:
                return token, True, service.list_devices(platform)
            except Exception as exc:
                return token, False, format_exception(exc)

        self._run_worker(task, on_result=self._on_devices_result)

    def _on_devices_result(self, outcome):
        if self._closed:
            return
        token, ok, payload = outcome
        if token != self._devices_token or token[1] != self.current_platform():
            return
        if ok:
            self._on_devices_loaded(payload)
        else:
            self._on_devices_error(payload)

    def _on_devices_loaded(self, devices):
        entries = self._device_entries(devices)
        previous = self.current_device()
        platform = self.current_platform()
        if not entries:
            self._syncing = True
            self.device_combo.blockSignals(True)
            try:
                self.device_combo.clear()
            finally:
                self.device_combo.blockSignals(False)
                self._syncing = False
            self._active_package = ""
            self._clear_packages()
            self._clear_process_ui()
            self._set_process_status("")
            self._set_status("未发现设备")
            self._log("未发现设备")
            self._update_gpu_controls()
            return

        preferred = previous
        if not any(device_id == preferred for device_id, _label in entries):
            preferred = self._last_device(platform)
        if not any(device_id == preferred for device_id, _label in entries):
            preferred = entries[0][0]

        self._syncing = True
        self.device_combo.blockSignals(True)
        try:
            self.device_combo.clear()
            for device_id, label in entries:
                self.device_combo.addItem(label, device_id)
            for position, (device_id, _label) in enumerate(entries):
                if device_id == preferred:
                    self.device_combo.setCurrentIndex(position)
                    break
        finally:
            self.device_combo.blockSignals(False)
            self._syncing = False
        self._set_status("发现 {} 个设备".format(len(entries)))
        self._log("发现 {} 个设备".format(len(entries)))
        device = self.current_device()
        if device:
            self._start_device_flow(device, preserve_package=(device == previous))
            if self.current_platform() == "iOS":
                self._maybe_check_ios_dependencies()
        self._update_gpu_controls()

    def _on_devices_error(self, message):
        self._set_status("获取设备失败")
        self._log("[错误] 获取设备失败: {}".format(message))
        self._update_gpu_controls()

    def _start_device_flow(self, device, *, preserve_package=False):
        self._cancel_process_poll()
        if not preserve_package:
            self._active_package = ""
            self._clear_packages()
        self._clear_process_ui()
        if not device:
            self._set_process_status("")
            self._update_gpu_controls()
            return
        self._set_process_status("正在读取应用列表…")
        self._update_gpu_controls()
        self._load_packages(device)

    def _on_device_changed(self, _index):
        if self._syncing or self._closed:
            return
        self._start_device_flow(self.current_device())
        self._update_gpu_controls()
        if self.current_platform() == "iOS":
            self._maybe_check_ios_dependencies()

    def _on_platform_changed(self, _text):
        if self._syncing or self._closed:
            return
        self._syncing = True
        try:
            self.device_combo.blockSignals(True)
            self.device_combo.clear()
            self.device_combo.blockSignals(False)
            self._cancel_process_poll()
            self._active_package = ""
            self._clear_packages()
            self._clear_process_ui()
            self._set_process_status("")
            self._packages_seq += 1
            self._packages_token = None
        finally:
            self._syncing = False
        self._update_unity_controls()
        if self.current_platform() != "Android":
            self._stop_unity_stats_timer()
            if self._unity_connected and self._service_supports("unity_disarm"):
                self._run_worker(
                    self._service.unity_disarm,
                    kwargs={
                        "stop": True,
                        "discard": not self._service_is_active(),
                    },
                )
            self._unity_connected = False
            self._unity_target_key = None
            self._set_unity_status("仅 Android 支持", "idle")
        elif self.unity_switch.isChecked():
            self._start_unity_stats_timer()
            self._maybe_arm_unity()
        self._update_ios_deps_controls()
        if self.current_platform() == "iOS":
            self._maybe_check_ios_dependencies(force=True)
        if self.current_platform() != "Android" and self._logcat_controller.is_running:
            self._stop_logcat()
        self._update_logcat_controls()
        self._reset_gpu_mode_for_platform()
        self._update_gpu_controls()
        self.refresh_devices()

    def refresh_packages(self):
        """Reload the package list for the selected device."""
        if self._reject_if_closed():
            return
        device = self.current_device()
        if not device:
            self._log("请先选择设备")
            self._set_status("请先选择设备")
            return
        self._set_process_status("正在读取应用列表…")
        self._load_packages(device)

    def _load_packages(self, device):
        if self._closed or self._service_closed():
            return
        platform = self.current_platform()
        self._packages_seq += 1
        token = (self._packages_seq, platform, device)
        self._packages_token = token
        service = self._service
        self._log("加载应用列表: {}".format(device))

        def task():
            try:
                return token, True, service.list_packages(platform, device)
            except Exception as exc:
                return token, False, format_exception(exc)

        self._run_worker(task, on_result=self._on_packages_result)

    def _on_packages_result(self, outcome):
        if self._closed:
            return
        token, ok, payload = outcome
        seq, platform, device = token
        if (
            seq != self._packages_seq
            or platform != self.current_platform()
            or device != self.current_device()
        ):
            return
        if ok:
            self._on_packages_loaded(payload)
        else:
            self._on_packages_error(payload)

    def _clear_packages(self):
        blocked = self.package_combo.blockSignals(True)
        try:
            self.package_combo.clear()
            self.package_combo.setCurrentIndex(-1)
            self.package_combo.setEditText("")
        finally:
            self.package_combo.blockSignals(blocked)

    def _on_packages_loaded(self, packages):
        items = sorted(
            {
                str(package).strip()
                for package in (packages or [])
                if str(package).strip()
            },
            key=str.casefold,
        )
        platform = self.current_platform()
        device = self.current_device()
        current = self.package_combo.currentText().strip()
        preferred_package, preferred_process = self._saved_target(platform, device)
        if preferred_package and preferred_package in items:
            selected = preferred_package
        elif current:
            # Keep a manually typed package across refreshes.
            selected = current
        else:
            selected = ""
        blocked = self.package_combo.blockSignals(True)
        try:
            self.package_combo.clear()
            self.package_combo.addItems(items)
            self.package_combo.setCurrentIndex(-1)
            if selected:
                self.package_combo.setEditText(selected)
        finally:
            self.package_combo.blockSignals(blocked)
        self._active_package = selected
        self._clear_process_ui()
        if selected:
            if preferred_package and selected == preferred_package:
                self._remember_selection(
                    package=selected, process=preferred_process or ""
                )
            self.refresh_processes()
        else:
            self._set_process_status("共 {} 个应用，搜索或选择包名".format(len(items)))
        self._update_gpu_controls()
        self._log("发现 {} 个应用".format(len(items)))

    def _on_packages_error(self, message):
        self._clear_packages()
        self._clear_process_ui()
        self._active_package = ""
        self._set_process_status("应用列表获取失败")
        self._set_status("获取应用列表失败")
        self._update_gpu_controls()
        self._log("[错误] 获取应用列表失败: {}".format(message))

    # ----------------------------------------------------- package/process UX

    def _set_process_status(self, text):
        self.process_status_label.setText(
            i18n.translate_text(str(text or ""))
        )

    def _cancel_process_poll(self):
        try:
            self._process_poll_timer.stop()
        except Exception:
            pass
        self._process_poll_attempts = 0

    def _on_package_activated(self, index):
        if self._closed:
            return
        text = self.package_combo.itemText(index) if index >= 0 else ""
        self._commit_package(text)

    def _on_package_completer_activated(self, text):
        if self._closed:
            return
        self.package_combo.setEditText(str(text))
        self._commit_package(str(text))

    def _on_package_editing_finished(self):
        if self._closed:
            return
        self._commit_package(self.package_combo.currentText().strip())

    def _commit_package(self, package, *, remember=True):
        package = str(package or "").strip()
        if package == self._active_package:
            return
        self._active_package = package
        self._cancel_process_poll()
        self._clear_process_ui()
        self._update_gpu_controls()
        if not package:
            self._set_process_status("请选择应用")
            return
        if remember:
            self._remember_selection(package=package, process="")
        self.refresh_processes()

    def _clear_process_ui(self):
        self._processes_seq += 1
        self._processes_token = None
        self._cancel_process_poll()
        blocked = self.process_combo.blockSignals(True)
        try:
            self.process_combo.clear()
            self.process_combo.setCurrentIndex(-1)
            self.process_combo.setEditText("")
        finally:
            self.process_combo.blockSignals(blocked)
        self._active_process = ""
        self._ios_process_rows = {}

    def refresh_processes(self, *args, silent=False):
        """Read the candidate process list for the selected package."""
        if self._closed or self._service_closed():
            return
        platform = self.current_platform()
        device = self.current_device()
        package = self.selected_package()
        if not device or not package:
            self._set_process_status("请选择应用")
            return
        loader = getattr(self._service, "list_processes", None)
        if not callable(loader):
            return
        self._processes_seq += 1
        token = (self._processes_seq, platform, device, package)
        self._processes_token = token
        if not silent:
            self._set_process_status("正在读取进程…")
        use_ios_rows = (
            platform == "iOS"
            and self._service_supports("list_ios_processes")
        )

        def task():
            try:
                if use_ios_rows:
                    rows = self._service.list_ios_processes(device, package)
                    processes = []
                    for row in rows or []:
                        if isinstance(row, dict):
                            value = row.get("process") or ""
                            if not value and row.get("pid") and row.get("name"):
                                value = "{}:{}".format(
                                    row.get("pid"), row.get("name")
                                )
                        else:
                            value = str(row or "").strip()
                        if value and value not in processes:
                            processes.append(value)
                    return token, True, (processes, list(rows or []))
                return token, True, loader(platform, device, package)
            except Exception as exc:
                return token, False, format_exception(exc)

        self._run_worker(task, on_result=self._on_processes_result)

    def _on_processes_result(self, outcome):
        if self._closed:
            return
        token, ok, payload = outcome
        if token != self._processes_token:
            return
        if ok:
            self._on_processes_loaded(payload)
        else:
            self._cancel_process_poll()
            self._set_process_status("读取进程失败")
            self._log("[错误] 读取进程失败: {}".format(payload))

    def _on_processes_loaded(self, processes):
        ios_rows = None
        if (
            isinstance(processes, tuple)
            and len(processes) == 2
            and isinstance(processes[1], (list, type(None)))
        ):
            processes, ios_rows = processes
        if ios_rows is not None:
            self._ios_process_rows = {
                str(row.get("process")): row
                for row in ios_rows
                if isinstance(row, dict) and row.get("process")
            }
        items = []
        for entry in processes or []:
            value = str(entry).strip()
            if value and value not in items:
                items.append(value)
        if not items:
            self.process_combo.setEditText("")
            self._active_process = ""
            self._set_process_status("未发现进程，可点击“启动应用”等待应用启动")
            self._process_poll_attempts = 0
            if not self._process_poll_timer.isActive():
                self._process_poll_timer.start()
            return
        self._cancel_process_poll()
        platform = self.current_platform()
        device = self.current_device()
        package = self.selected_package()
        _saved_package, preferred_process = self._saved_target(platform, device)
        selected = ""

        def process_name(candidate):
            prefix, separator, name = str(candidate).partition(":")
            if separator and prefix.isascii() and prefix.isdecimal():
                return name
            return str(candidate)

        if preferred_process and preferred_process in items:
            selected = preferred_process
        elif preferred_process:
            for candidate in items:
                if process_name(candidate) == preferred_process:
                    selected = candidate
                    break
        if not selected:
            for candidate in items:
                if process_name(candidate) == package:
                    selected = candidate
                    break
        if not selected:
            selected = items[0]
        blocked = self.process_combo.blockSignals(True)
        try:
            self.process_combo.clear()
            self.process_combo.addItems(items)
            self.process_combo.setCurrentIndex(-1)
            self.process_combo.setEditText(selected)
        finally:
            self.process_combo.blockSignals(blocked)
        self._active_process = selected
        self._remember_selection(package=package, process=selected)
        if self._unity_connected:
            self._unity_target_key = (device, package, selected)
        self._set_process_status("{} 个进程".format(len(items)))
        self._maybe_arm_unity()

    def _poll_processes(self):
        if self._closed or self._service_closed():
            self._cancel_process_poll()
            return
        if not self.selected_package() or self.process_combo.count() > 0:
            self._cancel_process_poll()
            return
        self._process_poll_attempts += 1
        if self._process_poll_attempts > 8:
            self._cancel_process_poll()
            return
        self.refresh_processes(silent=True)

    def _on_process_activated(self, index):
        if self._closed:
            return
        text = self.process_combo.itemText(index) if index >= 0 else ""
        self._commit_process(text)

    def _on_process_completer_activated(self, text):
        if self._closed:
            return
        self.process_combo.setEditText(str(text))
        self._commit_process(str(text))

    def _on_process_editing_finished(self):
        if self._closed:
            return
        self._commit_process(self.process_combo.currentText().strip())

    def _commit_process(self, process):
        process = str(process or "").strip()
        if process == self._active_process:
            return
        self._active_process = process
        package = self.selected_package()
        if package:
            self._remember_selection(package=package, process=process)
        if process:
            self._set_process_status("已选择进程")
            self._maybe_arm_unity(fresh=True)
        elif self.process_combo.count() == 0:
            self._set_process_status("未发现进程，可点击“启动应用”等待应用启动")

    def launch_selected_app(self):
        """Launch the selected package so its process becomes available."""
        if self._reject_if_closed():
            return
        if self._launch_in_flight:
            return
        platform = self.current_platform()
        device = self.current_device()
        package = self.selected_package()
        if not device or not package:
            self._log("请先选择设备和应用")
            self._set_status("请先选择设备和应用")
            return
        launcher = getattr(self._service, "launch_app", None)
        if not callable(launcher):
            self._log("[错误] 启动应用不可用")
            return
        self._launch_in_flight = True
        self.launch_app_button.setEnabled(False)
        self._set_status("正在启动应用…")
        self._log("启动应用: {}".format(package))
        worker = self._run_worker(
            launcher,
            args=(platform, device, package),
            on_result=self._on_launch_app_result,
            on_error=self._on_launch_app_error,
        )
        if worker is None:
            self._launch_in_flight = False
            self.launch_app_button.setEnabled(True)

    def _on_launch_app_result(self, _result):
        if self._closed:
            return
        self._launch_in_flight = False
        self.launch_app_button.setEnabled(True)
        self._log("应用已启动，1.5 秒后刷新进程")
        self._set_status("应用已启动")
        QTimer.singleShot(1500, self._refresh_processes_after_launch)

    def _refresh_processes_after_launch(self):
        if self._closed or self._service_closed():
            return
        self.refresh_processes()

    def _refresh_processes_after_gpu_restart(self):
        if self._closed or self._service_closed():
            return
        if not self.selected_package():
            return
        self.refresh_processes(silent=True)

    def _on_launch_app_error(self, message):
        if self._closed:
            return
        self._launch_in_flight = False
        self.launch_app_button.setEnabled(True)
        self._log("[错误] 启动应用失败: {}".format(message))
        self._set_status("启动应用失败")

    # ---------------------------------------------------------------- capture

    def start_capture(self):
        """Validate selection, resolve target and start APM in a worker."""
        if self._reject_if_closed():
            return
        if self._start_in_flight:
            return
        platform = self.current_platform()
        device = self.current_device()
        package = self.selected_package()
        process = self.selected_process()
        if not device:
            self._log("请先选择设备")
            self._set_status("请先选择设备")
            return
        if not package:
            self._log("请选择或输入包名")
            self._set_status("请选择或输入包名")
            return
        if platform == "iOS" and self._ios_deps_state in (
            "missing",
            "failed",
            "creating",
            "installing",
            "verifying",
        ):
            self._log(
                "[提示] iOS 依赖尚未就绪（{}），请先完成依赖检查/安装".format(
                    self._ios_deps_state
                )
            )

        self._cancel_process_poll()
        self._remember_selection(package=package, process=process or "")
        settings = self._read_settings()
        self._load_thresholds(settings)
        self._update_metrics_summary(settings)
        options = self._capture_options_from_settings(
            settings, platform, device, package, process
        )
        duration_ms = self._duration_ms_from_settings(settings)
        self._active_duration_ms = duration_ms
        self._pending_unity_request = bool(
            platform == "Android"
            and self.unity_switch.isChecked()
            and self._unity_capable()
        )
        unity_deep = bool(self._unity_deep_profiling)
        unity_areas = (
            list(self._unity_areas) if self._unity_areas is not None else None
        )
        self._start_in_flight = True
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        self.metric_grid.reset_history()
        self.live_charts.reset()
        self._set_status("正在启动采集…")
        self._log(
            "开始采集: {} @ {} ({})".format(package, device, platform)
        )
        if self._pending_unity_request:
            self._log("正在等待 Unity 连接（最长 {:.0f} 秒）…".format(
                UNITY_CONNECT_TIMEOUT_SECONDS
            ))
        service = self._service

        def task():
            if getattr(service, "is_closed", False):
                raise RuntimeError("DesktopService is closed")
            unity_wait_result = None
            if self._pending_unity_request:
                try:
                    wait = getattr(service, "unity_wait", None)
                    if callable(wait):
                        unity_wait_result = wait(
                            platform,
                            device,
                            package,
                            process=process,
                            deep_profiling=unity_deep,
                            areas=unity_areas,
                            record=False,
                            fresh=True,
                            timeout=UNITY_CONNECT_TIMEOUT_SECONDS,
                        )
                except Exception as exc:
                    unity_wait_result = {
                        "status": 0,
                        "available": False,
                        "msg": str(exc),
                    }
            target = service.select_target(
                platform=platform,
                device=device,
                package=package,
                process=process,
            )
            if getattr(service, "is_closed", False):
                raise RuntimeError("DesktopService is closed")
            try:
                session = service.start_apm(options)
            except Exception:
                if (
                    self._pending_unity_request
                    and isinstance(unity_wait_result, dict)
                    and unity_wait_result.get("available")
                ):
                    disarm = getattr(service, "unity_disarm", None)
                    if callable(disarm):
                        try:
                            disarm(stop=True, discard=True)
                        except Exception:
                            logger.debug(
                                "failed to release Unity after start error",
                                exc_info=True,
                            )
                raise
            unity_start_result = unity_wait_result
            if (
                self._pending_unity_request
                and isinstance(unity_wait_result, dict)
                and unity_wait_result.get("available")
            ):
                try:
                    starter = getattr(service, "unity_start", None)
                    if callable(starter):
                        unity_start_result = starter(
                            platform,
                            device,
                            package,
                            process=process,
                            deep_profiling=unity_deep,
                            areas=unity_areas,
                            record=True,
                        )
                except Exception as exc:
                    unity_start_result = {
                        "status": 0,
                        "available": False,
                        "msg": str(exc),
                    }
            return target, session, unity_start_result

        worker = self._run_worker(
            task,
            on_result=self._on_capture_started,
            on_error=self._on_start_error,
        )
        if worker is None:
            self._start_in_flight = False
            self._pending_unity_request = False
            self._set_running(self._service_is_active())

    def _on_capture_started(self, result):
        if self._closed:
            return
        self._start_in_flight = False
        target = None
        session = result
        unity_result = None
        if isinstance(result, (tuple, list)) and len(result) >= 2:
            target, session = result[0], result[1]
            if len(result) >= 3:
                unity_result = result[2]
        package = (
            self._field(session, "package", "")
            or self._field(target, "package", "")
            or self.selected_package()
        )
        device = (
            self._field(session, "device", "")
            or self._field(target, "device", "")
            or self.current_device()
        )
        pid = self._field(session, "pid", None)
        detail = "{} @ {}".format(package, device)
        if pid:
            detail += " (pid {})".format(pid)
        self._log("采集已开始: {}".format(detail))
        session_process = str(self._field(session, "process", "") or "")
        if session_process and session_process != self.selected_process():
            blocked = self.process_combo.blockSignals(True)
            try:
                self.process_combo.setEditText(session_process)
            finally:
                self.process_combo.blockSignals(blocked)
            self._active_process = session_process
            self._remember_selection(package=package, process=session_process)
        if self._pending_unity_request:
            if isinstance(unity_result, dict) and unity_result.get("available"):
                self._unity_connected = True
                self._unity_recording = True
                mode = (
                    "Protocol"
                    if unity_result.get("mode") == "protocol"
                    else "Helper"
                )
                version = unity_result.get("unity_version") or ""
                self._set_unity_status("已连接 · {}".format(mode), "success")
                self._log(
                    "Unity 采集已开始: {} {}".format(
                        mode, version
                    ).strip()
                )
                self._start_unity_stats_timer()
            else:
                message = (
                    unity_result.get("msg")
                    if isinstance(unity_result, dict)
                    else "Unity 不可用"
                ) or "Unity 不可用"
                self._unity_connected = False
                self._unity_recording = False
                self._set_unity_status("未连接", "idle")
                self._log(
                    "[提示] Unity 未连接，本次采集不含 Unity 数据: {}".format(
                        message
                    )
                )
        self._pending_unity_request = False
        self._set_status("采集中")
        self._set_running(True)
        if self._active_duration_ms > 0:
            self._duration_timer.start(int(self._active_duration_ms))
        self._update_unity_controls()

    def _on_start_error(self, message):
        if self._closed:
            return
        self._start_in_flight = False
        self._pending_unity_request = False
        self._duration_timer.stop()
        self._log("[错误] 开始采集失败: {}".format(message))
        self._set_status("开始采集失败")
        self._set_running(self._service_is_active())
        self._update_unity_controls()

    def _on_duration_elapsed(self):
        if self._closed:
            return
        if self._service_is_active() or self._start_in_flight:
            self._log("已达到设定采集时长，自动停止采集")
            self.stop_capture()

    def stop_capture(self):
        """Stop the active APM capture in a worker and archive the report."""
        if self._reject_if_closed():
            return
        if self._stop_in_flight:
            return
        self._duration_timer.stop()
        self._stop_in_flight = True
        self.stop_button.setEnabled(False)
        self._set_status("正在停止采集…")
        self._log("停止采集…")
        service = self._service

        def task():
            disarm = getattr(service, "unity_disarm", None)
            if callable(disarm):
                try:
                    disarm(stop=False, idle_only=False)
                except Exception:
                    logger.debug("failed to disarm Unity auto connect", exc_info=True)
            return service.stop_apm()

        worker = self._run_worker(
            task,
            on_result=self._on_capture_stopped,
            on_error=self._on_stop_error,
        )
        if worker is None:
            self._stop_in_flight = False
            self._set_running(self._service_is_active())

    def _on_capture_stopped(self, report):
        if self._closed:
            return
        self._stop_in_flight = False
        self._duration_timer.stop()
        self._stop_unity_stats_timer()
        if self._unity_recording or self._unity_connected:
            self._unity_recording = False
            self._unity_connected = False
            self._unity_target_key = None
            self._unity_recording = False
            self._set_unity_status("未连接", "idle")
        scene = self._field(report, "scene", "")
        if scene:
            self._log("采集已停止，报告: {}".format(scene))
            self._set_status("采集已停止 · {}".format(scene))
        else:
            self._log("采集已停止")
            self._set_status("采集已停止")
        self._set_running(self._service_is_active())
        self._update_unity_controls()
        self._refresh_unity_captures()

    def _on_stop_error(self, message):
        if self._closed:
            return
        self._stop_in_flight = False
        self._log("[错误] 停止采集失败: {}".format(message))
        self._set_status("停止采集失败")
        self._set_running(self._service_is_active())
        self._update_unity_controls()

    # --------------------------------------------------------------- logcat

    def _update_logcat_controls(self):
        if not hasattr(self, "logcat_panel"):
            return
        android = self.current_platform() == "Android"
        capable = self._service_supports("logcat_command")
        running = self._logcat_controller.is_running
        self.logcat_panel.setEnabled(android)
        if not android:
            self.logcat_panel.start_button.setEnabled(False)
            self.logcat_panel.stop_button.setEnabled(False)
            return
        self.logcat_panel.start_button.setEnabled(
            capable
            and not running
            and not self._logcat_command_in_flight
        )
        self.logcat_panel.stop_button.setEnabled(running)

    def _start_logcat(self, app_only=True):
        if self._reject_if_closed():
            return
        if self.current_platform() != "Android":
            self._log("Logcat 仅支持 Android 平台")
            self._set_status("Logcat 仅支持 Android 平台")
            return
        if self._logcat_command_in_flight:
            return
        if not self._service_supports("logcat_command"):
            self._log("[错误] 当前服务不支持 Logcat")
            self.logcat_panel.set_status("Logcat 不可用", "error")
            return
        device = self.current_device()
        if not device:
            self._log("请先选择设备")
            self._set_status("请先选择设备")
            return
        process = self.selected_process() if app_only else None
        self._logcat_command_in_flight = True
        self.logcat_panel.start_button.setEnabled(False)
        self.logcat_panel.set_status("正在启动 Logcat…", "busy")
        service = self._service

        def task():
            return service.logcat_command(
                "Android",
                device,
                process=process,
                app_only=bool(app_only),
            )

        self._run_worker(
            task,
            on_result=self._on_logcat_command,
            on_error=self._on_logcat_start_error,
        )

    def _on_logcat_command(self, command):
        self._logcat_command_in_flight = False
        if self._closed:
            return
        try:
            self.logcat_panel.clear()
            self._logcat_controller.start(command)
            self.logcat_panel.set_running(True)
            self._log("Logcat 已启动")
        except Exception as exc:
            self._logcat_controller.stop()
            self.logcat_panel.set_running(False)
            self.logcat_panel.set_status("Logcat 启动失败", "error")
            self._log("[错误] Logcat 启动失败: {}".format(exc))
        self._update_logcat_controls()

    def _on_logcat_start_error(self, message):
        self._logcat_command_in_flight = False
        if self._closed:
            return
        self.logcat_panel.set_running(False)
        self.logcat_panel.set_status("Logcat 启动失败", "error")
        self._log("[错误] Logcat 启动失败: {}".format(message))
        self._update_logcat_controls()

    def _on_logcat_line(self, line):
        if self._closed:
            return
        self.logcat_panel.append_line(line)

    def _on_logcat_error(self, message):
        if self._closed:
            return
        self.logcat_panel.append_error(message)
        self.logcat_panel.set_status("Logcat 错误", "error")
        self._log("[错误] Logcat: {}".format(message))

    def _on_logcat_finished(self):
        if self._closed:
            return
        if self.logcat_panel.is_running():
            self.logcat_panel.set_running(False)
            self.logcat_panel.set_status("Logcat 已停止", "idle")
        self._update_logcat_controls()

    def _stop_logcat(self):
        if self._closed:
            return
        if self._logcat_controller.is_running:
            self._log("停止 Logcat")
        self._logcat_controller.stop()
        self.logcat_panel.set_running(False)
        self.logcat_panel.set_status("Logcat 已停止", "idle")
        self._update_logcat_controls()

    # ------------------------------------------------------ unity session

    def _download_unity_helper(self):
        if self._reject_if_closed():
            return
        if not self._service_supports("export_unity_helper"):
            self._log("[错误] 采集脚本导出不可用")
            return
        path, _selected = QFileDialog.getSaveFileName(
            self,
            "保存 Unity 采集脚本",
            "perfcattle-unity-capture.zip",
            "ZIP (*.zip)",
        )
        if not path:
            return
        self._log("导出 Unity 采集脚本: {}".format(path))
        self._run_worker(
            self._service.export_unity_helper,
            args=(path,),
            on_result=self._on_unity_helper_result,
            on_error=lambda message: (
                self._log("[错误] 导出采集脚本失败: {}".format(message))
            ),
        )

    def _on_unity_helper_result(self, result):
        if self._closed:
            return
        if isinstance(result, dict) and result.get("status", 1) == 0:
            self._log(
                "[错误] 导出采集脚本失败: {}".format(
                    result.get("msg") or "unknown error"
                )
            )
            return
        path = (
            result.get("path")
            if isinstance(result, dict)
            else str(result or "")
        )
        self._log("Unity 采集脚本已保存: {}".format(path or ""))
        self._set_status("采集脚本已保存")

    # ---------------------------------------------------- iOS dependencies

    def _ios_deps_render(self, error=""):
        state = self._ios_deps_state
        version = self._ios_deps_version or "iOS"
        profile = self._ios_deps_profile or "modern"
        if state == "ready":
            self.ios_deps_label.setText(
                "{} 依赖已就绪（{}）".format(version, profile)
            )
            self.ios_deps_button.setText("重新检查")
        elif state in ("creating", "installing", "verifying"):
            self.ios_deps_label.setText(
                "正在准备 {} 依赖（{} · {}）…".format(
                    version, profile, state
                )
            )
            self.ios_deps_button.setText("安装中…")
        elif state in ("missing", "failed"):
            suffix = "：{}".format(error) if error else ""
            self.ios_deps_label.setText(
                "{} 依赖未就绪（{} · {}）{}".format(
                    version, profile, state, suffix
                )
            )
            self.ios_deps_button.setText("安装依赖")
        else:
            self.ios_deps_label.setText("尚未检查 iOS 采集依赖")
            self.ios_deps_button.setText("检查 iOS 依赖")
        self.ios_deps_label.setText(
            i18n.translate_text(self.ios_deps_label.text())
        )

    def _maybe_check_ios_dependencies(self, force=False):
        ios = self.current_platform() == "iOS"
        self._update_ios_deps_controls()
        if not ios or self._closed:
            return
        if not self._service_supports("ios_dependencies_check"):
            self.ios_deps_label.setText("当前服务不支持检查 iOS 依赖")
            return
        device = self.current_device()
        if not device:
            self.ios_deps_label.setText("选择设备后可检查 iOS 依赖")
            return
        if self._ios_deps_in_flight or self._ios_deps_installing:
            return
        if (
            not force
            and device == self._ios_deps_last_device
            and self._ios_deps_state == "ready"
        ):
            return
        self._ios_deps_last_device = device
        self._ios_deps_in_flight = True
        self.ios_deps_label.setText("正在检查 iOS 依赖…")
        self.ios_deps_button.setEnabled(False)
        self._run_worker(
            self._service.ios_dependencies_check,
            args=(device,),
            on_result=self._on_ios_deps_check_result,
            on_error=self._on_ios_deps_error,
        )

    def _on_ios_deps_check_result(self, result):
        self._ios_deps_in_flight = False
        if self._closed:
            return
        if isinstance(result, dict) and result.get("status") == 1:
            self._ios_deps_version = str(result.get("ios_version") or "")
            self._ios_deps_profile = str(result.get("profile") or "")
            self._ios_deps_state = str(result.get("state") or "unknown")
            self._ios_deps_render(result.get("error") or "")
            if self._ios_deps_state in ("creating", "installing", "verifying"):
                self._ios_deps_installing = True
                if not self._ios_deps_poll_timer.isActive():
                    self._ios_deps_poll_timer.start()
        else:
            message = (
                result.get("msg") if isinstance(result, dict) else str(result)
            )
            self._ios_deps_state = "unknown"
            self._ios_deps_profile = ""
            self.ios_deps_label.setText(
                "iOS 依赖检查失败: {}".format(message or "未知错误")
            )
            self.ios_deps_button.setText("重试检查")
        self._update_ios_deps_controls()

    def _on_ios_deps_button_clicked(self):
        if self._closed or self._ios_deps_in_flight or self._ios_deps_installing:
            return
        if not self._service_supports("ios_dependencies_check"):
            return
        if (
            self._ios_deps_state in ("ready", "unknown")
            or not self._ios_deps_profile
        ):
            self._maybe_check_ios_dependencies(force=True)
            return
        if not self._service_supports("ios_dependencies_install"):
            self._log("[错误] 当前服务不支持安装 iOS 依赖")
            return
        profile = self._ios_deps_profile
        answer = QMessageBox.question(
            self,
            "安装 iOS 依赖",
            "将从 PyPI 创建隔离 Python 环境并安装 iOS {} 采集依赖。\n"
            "需要网络连接，是否继续？".format(profile),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        self._ios_deps_installing = True
        self._ios_deps_state = "creating"
        self.ios_deps_label.setText(
            "正在安装 iOS 依赖（{}）…".format(profile)
        )
        self.ios_deps_button.setEnabled(False)
        self._log("开始安装 iOS 依赖: {}".format(profile))
        self._run_worker(
            self._service.ios_dependencies_install,
            args=(profile,),
            on_result=self._on_ios_deps_install_result,
            on_error=self._on_ios_deps_error,
        )

    def _on_ios_deps_install_result(self, result):
        if self._closed:
            return
        if isinstance(result, dict) and result.get("status") == 1:
            self._ios_deps_state = str(result.get("state") or "creating")
            self._ios_deps_profile = str(
                result.get("profile") or self._ios_deps_profile
            )
            self._ios_deps_render(result.get("error") or "")
            if self._ios_deps_state in ("creating", "installing", "verifying"):
                self._ios_deps_installing = True
                if not self._ios_deps_poll_timer.isActive():
                    self._ios_deps_poll_timer.start()
            else:
                self._ios_deps_installing = False
        else:
            message = (
                result.get("msg") if isinstance(result, dict) else str(result)
            ) or "unknown error"
            self._ios_deps_installing = False
            self._ios_deps_state = "failed"
            self.ios_deps_label.setText(
                "iOS 依赖安装失败: {}".format(message)
            )
            self.ios_deps_button.setText("重试安装")
            self._log("[错误] iOS 依赖安装失败: {}".format(message))
        self._update_ios_deps_controls()

    def _poll_ios_deps_status(self):
        if (
            self._closed
            or self.current_platform() != "iOS"
            or not self._ios_deps_profile
            or self._ios_deps_in_flight
            or not self._service_supports("ios_dependencies_status")
        ):
            return
        self._ios_deps_in_flight = True
        profile = self._ios_deps_profile
        self._run_worker(
            self._service.ios_dependencies_status,
            args=(profile,),
            on_result=self._on_ios_deps_status_result,
            on_error=self._on_ios_deps_error,
        )

    def _on_ios_deps_status_result(self, result):
        self._ios_deps_in_flight = False
        if self._closed:
            return
        if isinstance(result, dict) and result.get("status") == 1:
            state = str(result.get("state") or "unknown")
            self._ios_deps_state = state
            if state not in ("creating", "installing", "verifying"):
                self._ios_deps_installing = False
                self._ios_deps_poll_timer.stop()
                if state == "ready":
                    self._log("iOS 依赖安装完成")
                elif state == "failed":
                    self._log(
                        "[错误] iOS 依赖安装失败: {}".format(
                            result.get("error") or "unknown error"
                        )
                    )
            self._ios_deps_render(result.get("error") or "")
        else:
            message = (
                result.get("msg") if isinstance(result, dict) else str(result)
            )
            self.ios_deps_label.setText(
                "读取依赖状态失败: {}".format(message or "未知错误")
            )
        self._update_ios_deps_controls()

    def _on_ios_deps_error(self, message):
        self._ios_deps_in_flight = False
        self._ios_deps_installing = False
        try:
            self._ios_deps_poll_timer.stop()
        except Exception:
            pass
        if self._closed:
            return
        self._ios_deps_state = "failed"
        self.ios_deps_label.setText(
            "iOS 依赖操作失败: {}".format(message)
        )
        self.ios_deps_button.setText("重试")
        self._log("[错误] iOS 依赖操作失败: {}".format(message))
        self._update_ios_deps_controls()

    def _on_unity_switch_toggled(self, checked):
        if self._closed:
            return
        self._save_unity_settings(enabled=bool(checked))
        if not self._unity_capable():
            self._update_unity_controls()
            return
        if checked:
            if self.current_platform() != "Android":
                self._log("Unity Profiler 仅支持 Android 平台")
                self._set_unity_status("仅 Android 支持", "idle")
                self._update_unity_controls()
                return
            device = self.current_device()
            package = self.selected_package()
            if not device or not package:
                self._set_unity_hint(
                    "请先选择设备和应用，Unity 连接会自动开始"
                )
                self.unity_stats_panel.setVisible(True)
                self._set_unity_status("等待目标", "busy")
                self._update_unity_controls()
                return
            self.unity_stats_panel.setVisible(True)
            self._set_unity_status("正在连接…", "busy")
            self._start_unity_stats_timer()
            self._maybe_arm_unity(fresh=True, allow_active=True)
        else:
            self._stop_unity_stats_timer()
            self._unity_connected = False
            self._unity_target_key = None
            self._unity_recording = False
            self._set_unity_status("未连接", "idle")
            self.unity_stats_panel.setVisible(False)
            if self._service_supports("unity_disarm"):
                self._run_worker(
                    self._service.unity_disarm,
                    kwargs={
                        "stop": True,
                        "discard": not self._service_is_active(),
                    },
                )
        self._update_unity_controls()

    def _maybe_arm_unity(self, fresh=False, allow_active=False):
        if self._closed or not self.unity_switch.isChecked():
            return
        if self.current_platform() != "Android" or not self._unity_capable():
            return
        active = self._service_is_active()
        if active and not allow_active:
            return
        if self._unity_arm_in_flight:
            return
        device = self.current_device()
        package = self.selected_package()
        if not device or not package:
            return
        if not self._service_supports("unity_arm"):
            return
        process = self.selected_process()
        target_key = (device, package, process)
        if (
            self._unity_connected
            and not fresh
            and target_key == self._unity_target_key
        ):
            return
        self._unity_target_key = target_key
        platform = self.current_platform()
        deep = bool(self._unity_deep_profiling)
        areas = (
            list(self._unity_areas) if self._unity_areas is not None else None
        )
        self._unity_arm_in_flight = True
        self._set_unity_status("正在连接…", "busy")
        service = self._service

        def task():
            try:
                return service.unity_arm(
                    platform,
                    device,
                    package,
                    process=process,
                    deep_profiling=deep,
                    areas=areas,
                    record=bool(active),
                    fresh=bool(fresh),
                )
            except Exception as exc:
                return {"status": 0, "available": False, "msg": str(exc)}

        worker = self._run_worker(
            task,
            on_result=self._on_unity_arm_result,
            on_error=self._on_unity_arm_error,
        )
        if worker is None:
            self._unity_arm_in_flight = False

    def _on_unity_arm_result(self, result):
        self._unity_arm_in_flight = False
        if self._closed:
            return
        if (
            not self.unity_switch.isChecked()
            or self.current_platform() != "Android"
        ):
            self._unity_connected = False
            self._set_unity_status("未连接", "idle")
            self._update_unity_controls()
            return
        self._start_unity_stats_timer()
        available = isinstance(result, dict) and bool(result.get("available"))
        if available:
            self._unity_connected = True
            if result.get("recording") is not None:
                self._unity_recording = bool(result.get("recording"))
            mode = (
                "Protocol"
                if result.get("mode") == "protocol"
                else "Helper"
            )
            self._set_unity_status("已连接 · {}".format(mode), "success")
            self.unity_stats_panel.setVisible(True)
            self._set_unity_hint(
                "Unity 已连接，实时刷新游戏内指标；开始采集后写入报告"
            )
            self._start_unity_stats_timer()
            self._log("Unity 已连接: {} {}".format(
                mode, result.get("unity_version") or ""
            ).strip())
            self._refresh_unity_captures()
        elif isinstance(result, dict) and result.get("arming"):
            self._set_unity_status("等待 Unity…", "busy")
            message = result.get("msg") or "游戏启动后会自动连接"
            self._set_unity_hint("等待 Unity 连接：{}".format(message))
        else:
            message = (
                result.get("msg")
                if isinstance(result, dict)
                else "Unity 连接失败"
            ) or "Unity 连接失败"
            self._set_unity_status("未连接", "idle")
            self._set_unity_hint("Unity 未连接：{}".format(message))
            self._log("[提示] Unity 未连接: {}".format(message))
        self._update_unity_controls()

    def _on_unity_arm_error(self, message):
        self._unity_arm_in_flight = False
        if self._closed:
            return
        if not self.unity_switch.isChecked():
            self._unity_connected = False
            self._update_unity_controls()
            return
        self._set_unity_status("连接失败", "error")
        self._set_unity_hint("Unity 连接失败：{}".format(message))
        self._log("[错误] Unity 连接失败: {}".format(message))
        self._update_unity_controls()

    @staticmethod
    def _unity_stats_reason(reason, msg=""):
        texts = {
            "protocol_mode": "Protocol 模式正在解析原始 Profiler 流，等待计数器…",
            "parse_error": "原始 Profiler 流解析失败，请确认 Unity 版本为 2022.2+",
            "unsupported_version": "当前 Unity Profiler 流版本暂不支持解析",
            "helper_outdated": "游戏内采集脚本版本过旧，请更新 Helper 脚本",
            "no_markers": "已连接 Unity，等待 Profiler 计数器上报…",
            "unsupported_unity_version": "当前 Unity 版本不支持 ProfilerRecorder",
            "not_running": "等待 Unity 连接；游戏启动后会自动连接",
        }
        text = texts.get(reason, "Unity 指标暂不可用")
        return "{}：{}".format(text, msg) if msg else text

    def _poll_unity_stats(self):
        if self._closed or not self.unity_switch.isChecked():
            return
        if self.current_platform() != "Android":
            return
        if not self._service_supports("unity_stats"):
            return
        if self._unity_stats_in_flight or self._unity_snapshot_running:
            return
        self._unity_stats_in_flight = True
        worker = self._run_worker(
            self._service.unity_stats,
            on_result=self._on_unity_stats_result,
            on_error=self._on_unity_stats_error,
        )
        if worker is None:
            self._unity_stats_in_flight = False

    def _on_unity_stats_result(self, result):
        self._unity_stats_in_flight = False
        if self._closed:
            return
        if (
            not self.unity_switch.isChecked()
            or self.current_platform() != "Android"
        ):
            self._unity_connected = False
            self._update_unity_controls()
            return
        if isinstance(result, dict) and result.get("available"):
            first = not self._unity_connected
            self._unity_connected = True
            self.unity_stats_panel.setVisible(True)
            mode = (
                "Protocol"
                if result.get("mode") == "protocol"
                else "Helper"
            )
            recording = bool(result.get("recording"))
            self._set_unity_status(
                "{} · {}".format("已录制" if recording else "已连接", mode),
                "success",
            )
            values = result.get("values")
            values = values if isinstance(values, dict) else {}
            for defn in UNITY_TILES:
                label = self.unity_tile_labels.get(defn[0])
                if label is not None:
                    label.setText(_format_unity_tile(defn, values.get(defn[0])))
            hint = (
                "来自游戏内 ProfilerRecorder，每 0.5 秒采样、1 秒刷新。"
                if mode == "Helper"
                else "由 Protocol 模式实时解析 Unity Profiler 原始流，1 秒刷新。"
            )
            missing = result.get("missing") or []
            if isinstance(missing, list) and missing:
                hint += " 未提供：{}".format(", ".join(str(m) for m in missing))
            if result.get("frame") is not None:
                hint += " 当前帧：{}".format(result.get("frame"))
            self._set_unity_hint(hint)
            if first:
                self._log("Unity 面板已连接: {} {}".format(
                    mode, result.get("unity_version") or ""
                ).strip())
            self._update_unity_controls()
        else:
            self._unity_connected = False
            if self.unity_switch.isChecked():
                self.unity_stats_panel.setVisible(True)
                if not self._unity_arm_in_flight:
                    self._set_unity_status("等待 Unity…", "busy")
                reason = result.get("reason") if isinstance(result, dict) else ""
                message = result.get("msg") if isinstance(result, dict) else ""
                self._set_unity_hint(
                    self._unity_stats_reason(reason, message or "")
                )
            self._update_unity_controls()

    def _on_unity_stats_error(self, message):
        self._unity_stats_in_flight = False
        if self._closed:
            return
        if not self.unity_switch.isChecked():
            self._update_unity_controls()
            return
        if self.unity_switch.isChecked():
            self._set_unity_hint(
                "Unity 状态读取失败：{}".format(message)
            )

    def _unity_snapshot(self):
        if self._reject_if_closed():
            return
        if self._unity_snapshot_running:
            return
        if (
            self._unity_capable()
            and not self._unity_connected
        ):
            self._log("请先连接 Unity（打开 Unity Profiler 开关并等待连接成功）")
            self._set_status("Unity 未连接")
            return
        loader = getattr(self._service, "unity_snapshot", None)
        if not callable(loader) or not self._service_supports("unity_snapshot"):
            self._log("[错误] MemoryProfiler 抓取不可用")
            return
        self._unity_snapshot_running = True
        self._update_unity_controls()
        self._set_status("正在抓取 MemoryProfiler 快照…")
        self._log("MemoryProfiler 快照抓取开始")
        worker = self._run_worker(
            loader,
            on_result=self._on_unity_snapshot_result,
            on_error=self._on_unity_snapshot_error,
        )
        if worker is None:
            self._unity_snapshot_running = False
            self._update_unity_controls()

    def _on_unity_snapshot_result(self, result):
        self._unity_snapshot_running = False
        if self._closed:
            return
        self._update_unity_controls()
        if isinstance(result, dict) and result.get("status") == 1:
            name = result.get("name") or result.get("file") or "snapshot"
            size = result.get("size") or 0
            try:
                size_text = "{:.2f} MB".format(float(size) / 1024 / 1024)
            except (TypeError, ValueError):
                size_text = ""
            text = "MemoryProfiler 快照已保存: {} {}".format(
                name, size_text
            ).strip()
            warning = result.get("warning")
            if warning:
                text += "（{}）".format(warning)
            self._log(text)
            self._set_status("内存快照已保存")
            self._refresh_unity_captures()
        else:
            message = (
                result.get("msg") if isinstance(result, dict) else str(result)
            ) or "snapshot failed"
            self._log("[错误] MemoryProfiler 抓取失败: {}".format(message))
            self._set_status("内存快照抓取失败")

    def _on_unity_snapshot_error(self, message):
        self._unity_snapshot_running = False
        if self._closed:
            return
        self._update_unity_controls()
        self._log("[错误] MemoryProfiler 抓取失败: {}".format(message))
        self._set_status("内存快照抓取失败")

    def _unity_area_catalog(self):
        versions = None
        getter = getattr(self._service, "unity_versions", None)
        if callable(getter) and self._service_supports("unity_versions"):
            try:
                versions = getter()
            except Exception:
                versions = None
        if isinstance(versions, dict):
            areas = versions.get("areas")
            defaults = versions.get("default_areas")
            if isinstance(areas, list) and areas:
                if not isinstance(defaults, list):
                    defaults = [
                        item.get("name")
                        for item in areas
                        if isinstance(item, dict)
                        and item.get("default_enabled", True)
                    ]
                return areas, list(defaults)
        areas = unity_supported_areas()
        defaults = unity_default_areas()
        return areas, list(defaults)

    def _open_unity_options(self):
        if self._reject_if_closed():
            return
        areas, defaults = self._unity_area_catalog()
        selected = set(
            self._unity_areas if self._unity_areas is not None else defaults
        )
        dialog = QDialog(self)
        dialog.setWindowTitle("Unity Profiler 模块")
        dialog.setMinimumWidth(560)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)
        deep = QCheckBox("Deep Profiling（仅影响后续帧，需要构建支持）", dialog)
        deep.setChecked(bool(self._unity_deep_profiling))
        layout.addWidget(deep)
        hint = QLabel(
            "Profiler Modules 会立即发送给 Player；Helper 模式不支持这两项设置。",
            dialog,
        )
        hint.setProperty("role", "sectionSubtitle")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(8)
        checks = {}
        for index, area in enumerate(areas or []):
            if not isinstance(area, dict):
                continue
            name = str(area.get("name") or "")
            if not name:
                continue
            label = str(area.get("label") or name)
            check = QCheckBox(label, dialog)
            check.setChecked(name in selected)
            grid.addWidget(check, index // 3, index % 3)
            checks[name] = check
        layout.addLayout(grid)
        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel, dialog
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        i18n.apply_language(dialog)
        if dialog.exec() != QDialog.Accepted:
            return
        self._unity_deep_profiling = bool(deep.isChecked())
        if checks:
            self._unity_areas = [
                name for name, check in checks.items() if check.isChecked()
            ]
        else:
            self._unity_areas = None
        self._save_unity_settings()
        self._log(
            "Unity Profiler 设置已更新: 模块 {}/{} · Deep {}".format(
                len(self._unity_areas or []),
                len(checks) if checks else 0,
                "ON" if self._unity_deep_profiling else "OFF",
            )
        )
        if self._unity_connected and self._service_supports("unity_options"):
            areas_value = (
                list(self._unity_areas)
                if self._unity_areas is not None
                else None
            )
            deep_value = bool(self._unity_deep_profiling)
            service = self._service

            def task():
                return service.unity_options(
                    deep_profiling=deep_value, areas=areas_value
                )

            self._run_worker(
                task,
                on_result=self._on_unity_options_result,
                on_error=lambda msg: self._log(
                    "[错误] Unity 设置应用失败: {}".format(msg)
                ),
            )
        else:
            self._log("Unity 设置已保存，下次连接时生效")

    def _on_unity_options_result(self, result):
        if self._closed:
            return
        if isinstance(result, dict) and result.get("status") == 1:
            ignored = result.get("ignored_options") or []
            if ignored:
                self._log(
                    "Unity 设置已应用；Helper 模式忽略: {}".format(
                        ", ".join(str(item) for item in ignored)
                    )
                )
            else:
                self._log("Unity 设置已应用")
        else:
            message = (
                result.get("msg") if isinstance(result, dict) else str(result)
            ) or "apply options failed"
            self._log("[错误] Unity 设置应用失败: {}".format(message))

    def _refresh_unity_captures(self):
        if self._closed or not self._service_supports("list_unity_captures"):
            return
        service = self._service

        def task():
            items = []
            for kind in ("memory", "frame"):
                try:
                    rows = service.list_unity_captures(kind) or []
                except Exception:
                    rows = []
                for row in rows:
                    if isinstance(row, dict):
                        entry = dict(row)
                        entry["kind"] = row.get("kind") or kind
                        items.append(entry)
            unified_lister = getattr(service, "list_unified_captures", None)
            if callable(unified_lister):
                try:
                    rows = unified_lister() or []
                except Exception:
                    rows = []
                for row in rows:
                    if isinstance(row, dict):
                        entry = dict(row)
                        entry["kind"] = "unified"
                        items.append(entry)
            items.sort(
                key=lambda entry: (
                    str(entry.get("captured_at") or ""),
                    str(entry.get("name") or ""),
                ),
                reverse=True,
            )
            return items

        self._run_worker(task, on_result=self._on_unity_captures_result)

    def _on_unity_captures_result(self, items):
        if self._closed:
            return
        self.unity_capture_list.clear()
        for row in (items or [])[:50]:
            if not isinstance(row, dict):
                continue
            kind = str(row.get("kind") or "")
            kind_label = {
                "memory": "内存",
                "unified": "综合帧",
            }.get(kind, "渲染帧")
            parts = [kind_label]
            captured_at = str(row.get("captured_at") or "").strip()
            if captured_at:
                parts.append(captured_at)
            app = str(row.get("app") or row.get("scene") or "").strip()
            if app:
                parts.append(app)
            name = str(row.get("name") or "").strip()
            if name:
                parts.append(name)
            item = QListWidgetItem(" · ".join(parts))
            item.setData(Qt.UserRole, row)
            item.setToolTip("双击查看 {}".format(name))
            self.unity_capture_list.addItem(item)
        self._update_unity_capture_empty()

    def _open_unity_capture_item(self, item):
        if item is None or self._closed:
            return
        row = item.data(Qt.UserRole)
        if not isinstance(row, dict):
            return
        scene = str(row.get("scene") or "")
        name = str(row.get("name") or "")
        kind = str(row.get("kind") or "")
        loader_method = (
            "load_unified_capture" if kind == "unified" else "load_unity_capture"
        )
        loader = getattr(self._service, loader_method, None)
        if not callable(loader) or not self._service_supports(loader_method):
            self._log("[错误] 抓取详情不可用")
            return
        if not scene or not name:
            return
        self._run_worker(
            loader,
            args=(scene, name),
            on_result=self._on_unity_capture_loaded,
            on_error=lambda msg: self._log(
                "[错误] 加载抓取失败: {}".format(msg)
            ),
        )

    def _on_unity_capture_loaded(self, payload):
        if self._closed:
            return
        if not isinstance(payload, dict) or not isinstance(
            payload.get("data"), dict
        ):
            self._log("[错误] 抓取数据无效")
            return
        dialog = QDialog(self)
        dialog.setAttribute(Qt.WA_DeleteOnClose, True)
        kind = str(payload.get("kind") or "")
        kind_label = {
            "memory": "内存快照",
            "unified": "严格综合帧",
        }.get(kind, "渲染帧")
        dialog.setWindowTitle(
            "{} · {}".format(kind_label, payload.get("name") or "")
        )
        dialog.resize(1040, 740)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(12, 10, 12, 10)
        detail = CaptureDetail(dialog)
        layout.addWidget(detail, 1)
        report = ReportData(
            scene=str(payload.get("scene") or ""),
            path=str(payload.get("report_dir") or ""),
        )
        try:
            detail.set_document(
                payload.get("data"),
                kind=payload.get("kind"),
                report=report,
                name=str(payload.get("name") or ""),
            )
        except Exception:
            logger.exception("failed to render Unity capture detail")
        self._capture_dialogs.append(dialog)

        def cleanup(_result=None, d=dialog):
            if d in self._capture_dialogs:
                self._capture_dialogs.remove(d)

        i18n.apply_language(dialog)
        dialog.finished.connect(cleanup)
        dialog.show()

    def capture_unity_frame(self):
        """Trigger Unity FrameDebugger capture through the application facade."""
        if self._reject_if_closed():
            return
        if self._unity_in_flight:
            return
        if self._unity_capable() and not self._unity_connected:
            self._log("请先连接 Unity（打开 Unity Profiler 开关并等待连接成功）")
            self._set_status("Unity 未连接")
            return
        frames = (
            int(self.unity_frames_spin.value())
            if hasattr(self, "unity_frames_spin")
            else 1
        )
        timeout = 10
        self._unity_in_flight = True
        self._unity_started_logged = True
        self._unity_terminal = False
        self._unity_failure_logged = False
        self._update_unity_controls()
        self._set_status("正在抓取 Unity 帧…")
        self._log("FrameDebugger 抓帧开始")
        worker = self._run_worker(
            self._service.capture_unity_frame,
            kwargs={"frames": frames, "timeout": timeout},
            on_result=self._on_unity_frame_result,
            on_error=self._on_unity_error,
        )
        if worker is None:
            self._unity_in_flight = False
            self._update_unity_controls()

    def _on_unity_frame_result(self, result):
        if self._closed:
            return
        self._unity_in_flight = False
        self._update_unity_controls()
        if self._unity_terminal:
            return
        if isinstance(result, dict):
            if result.get("status") == 1:
                parts = ["FrameDebugger 抓帧完成"]
                name = result.get("name") or result.get("msg") or ""
                if name:
                    parts.append(str(name))
                frames = result.get("frames")
                if frames and int(frames) > 1:
                    parts.append("{} 帧".format(frames))
                events = result.get("event_count")
                if events is not None:
                    parts.append("{} 个事件".format(events))
                warning = result.get("warning")
                if warning:
                    parts.append("警告: {}".format(warning))
                self._log(" · ".join(parts))
                self._set_status("抓帧完成")
                self._refresh_unity_captures()
            else:
                message = result.get("msg") or "capture failed"
                self._log("[错误] FrameDebugger 抓帧失败: {}".format(message))
                self._set_status("抓帧失败")
        else:
            self._log("FrameDebugger 抓帧结果: {}".format(result))
            self._set_status("抓帧完成")

    def _on_unity_error(self, message):
        if self._closed:
            return
        self._unity_in_flight = False
        self._update_unity_controls()
        if not self._unity_terminal:
            self._log("[错误] FrameDebugger 抓帧失败: {}".format(message))
            self._set_status("抓帧失败")

    # -------------------------------------------------------- gpu frame capture

    def browse_gpu_exe(self):
        """Choose the GPU target executable (QFileDialog is monkeypatchable)."""
        if self._reject_if_closed():
            return ""
        path, _selected = QFileDialog.getOpenFileName(
            self,
            "选择 GPU 目标程序",
            "",
            "可执行文件 (*.exe);;所有文件 (*)",
        )
        if path:
            self.gpu_exe_edit.setText(str(path))
        return str(path or "")

    def _gpu_supports(self, method):
        """True when the bridge (or its core) exposes a GPU capture method."""
        if callable(getattr(self._service, method, None)):
            return True
        core = getattr(self._service, "core", None)
        return callable(getattr(core, method, None))

    def _gpu_android_capable(self):
        return self._gpu_supports("gpu_capture_android_frame")

    def _unified_supported(self):
        return self._gpu_supports(
            "unified_android_frame_capture"
        ) and self._gpu_supports("unified_trigger_android_capture")

    def _gpu_desktop_capable(self):
        return self._gpu_supports("gpu_capture_desktop_frame")

    def _gpu_mode(self):
        data = self.gpu_mode_combo.currentData()
        return str(data or "desktop")

    def _set_gpu_mode(self, mode):
        index = self.gpu_mode_combo.findData(str(mode))
        if index < 0 or index == self.gpu_mode_combo.currentIndex():
            return
        blocked = self.gpu_mode_combo.blockSignals(True)
        try:
            self.gpu_mode_combo.setCurrentIndex(index)
        finally:
            self.gpu_mode_combo.blockSignals(blocked)

    def _reset_gpu_mode_for_platform(self):
        if not hasattr(self, "gpu_mode_combo"):
            return
        if self.current_platform() == "Android" and self._gpu_android_capable():
            self._set_gpu_mode("android")
        else:
            self._set_gpu_mode("desktop")

    def _on_gpu_mode_changed(self, _index):
        if self._closed:
            return
        self._update_gpu_controls()

    def _update_gpu_controls(self):
        if not hasattr(self, "gpu_mode_combo"):
            return
        android_capable = self._gpu_android_capable()
        desktop_capable = self._gpu_desktop_capable()
        platform_android = self.current_platform() == "Android"
        mode = self._gpu_mode()
        if mode == "android" and (not platform_android or not android_capable):
            mode = "desktop"
            self._set_gpu_mode("desktop")
        elif (
            mode == "desktop"
            and not desktop_capable
            and android_capable
            and platform_android
        ):
            mode = "android"
            self._set_gpu_mode("android")
        android_mode = mode == "android"
        self.gpu_android_row_widget.setVisible(android_mode)
        self.gpu_desktop_row_widget.setVisible(not android_mode)
        self.gpu_mode_combo.setEnabled(
            not self._gpu_in_flight and android_capable and desktop_capable
        )
        device = self.current_device()
        package = self.selected_package()
        if android_mode:
            if device and package:
                self.gpu_android_target_label.setText(
                    i18n.translate_text(
                        "{} · {}（Activity 自动解析）".format(device, package)
                    )
                )
            elif device:
                self.gpu_android_target_label.setText(
                    i18n.translate_text(
                        "请在上方选择应用包名（设备: {}）".format(device)
                    )
                )
            else:
                self.gpu_android_target_label.setText(
                    i18n.translate_text(
                        "请先在上方选择 Android 设备与包名"
                    )
                )
            if self._gpu_trigger_in_flight or self._gpu_triggered:
                hint = "正在抓取当前画面并归档…"
            elif self._gpu_armed:
                hint = "第 2 步：在手机上进入目标画面，然后点击「② 抓取当前帧」"
            elif self._gpu_in_flight:
                hint = "正在重启应用并加载 GPU 抓帧层，请稍候…"
            else:
                hint = (
                    "抓帧需要重启应用以加载 GPU 层：第 1 步点击"
                    "「① 重启应用并准备抓帧」，进入目标画面后第 2 步"
                    "点击「② 抓取当前帧」"
                )
            self.gpu_hint_label.setText(i18n.translate_text(hint))
        else:
            self.gpu_hint_label.setText(
                i18n.translate_text("捕获本地 D3D11 / D3D12 程序帧数据")
            )
        self.gpu_timeout_label.setVisible(not android_mode)
        self.gpu_timeout_spin.setVisible(not android_mode)
        self.gpu_frames_label.setVisible(not android_mode)
        self.gpu_frames_spin.setVisible(not android_mode)
        self.gpu_trigger_button.setVisible(android_mode)
        if android_mode:
            self.gpu_capture_button.setText(
                i18n.translate_text("① 重启应用并准备抓帧")
            )
            if self._gpu_trigger_in_flight or self._gpu_triggered:
                state_text = i18n.tr("抓取中…", "Capturing…")
                state = "busy"
            elif self._gpu_armed:
                api_text = str(self._gpu_detected_api or "").upper()
                state_text = (
                    i18n.tr("已重启 · {}，等待抓取", "Restarted · {} · Waiting").format(
                        api_text
                    )
                    if api_text
                    else i18n.tr("已重启，等待抓取", "Restarted · Waiting")
                )
                state = "success"
            elif self._gpu_in_flight:
                state_text = i18n.tr("正在重启…", "Restarting…")
                state = "busy"
            else:
                state_text = i18n.tr("未准备", "Not Ready")
                state = "idle"
            set_status_pill(self.gpu_android_state_label, state_text, state)
        else:
            self.gpu_capture_button.setText(i18n.translate_text("GPU 抓帧"))
            self.gpu_android_state_label.setText(i18n.translate_text("未准备"))
        capable = android_capable if android_mode else desktop_capable
        unified_capable = bool(android_mode and self._unified_supported())
        self.unified_capture_button.setVisible(bool(android_mode))
        self.unified_trigger_button.setVisible(bool(android_mode))
        self.unified_hint_label.setVisible(bool(android_mode))
        if not self._gpu_in_flight and not self._unified_in_flight:
            self.gpu_capture_button.setEnabled(bool(capable))
            self.gpu_cancel_button.setEnabled(False)
            self.gpu_trigger_button.setEnabled(False)
            self.unified_capture_button.setEnabled(unified_capable)
            self.unified_trigger_button.setEnabled(False)
        elif self._unified_in_flight:
            self.gpu_capture_button.setEnabled(False)
            self.gpu_cancel_button.setEnabled(True)
            self.gpu_trigger_button.setEnabled(False)
            self.unified_capture_button.setEnabled(False)
            self.unified_trigger_button.setEnabled(
                bool(
                    self._unified_armed
                    and not self._unified_trigger_in_flight
                )
            )
        else:
            self.gpu_capture_button.setEnabled(False)
            self.gpu_cancel_button.setEnabled(True)
            self.gpu_trigger_button.setEnabled(
                bool(
                    android_mode
                    and self._gpu_armed
                    and not self._gpu_trigger_in_flight
                )
            )
            self.unified_capture_button.setEnabled(False)
            self.unified_trigger_button.setEnabled(False)
        # Lock the target selection while an Android GPU session is armed so
        # the displayed device/package cannot diverge from the running capture.
        target_locked = bool(
            (self._gpu_in_flight or self._unified_in_flight) and android_mode
        )
        for widget in (
            self.platform_combo,
            self.device_combo,
            self.package_combo,
            self.package_refresh_button,
            self.process_combo,
            self.process_refresh_button,
            self.launch_app_button,
            self.refresh_button,
        ):
            try:
                widget.setEnabled(not target_locked)
            except Exception:
                pass

    def gpu_capture(self):
        """Run the selected GPU capture flow (Android app or Windows exe)."""
        if self._reject_if_closed():
            return
        if self._gpu_in_flight:
            return
        if self._gpu_mode() == "android":
            self._gpu_capture_android()
        else:
            self._gpu_capture_desktop()

    def _gpu_capture_desktop(self):
        """Run the desktop GPU capture flow in a worker thread."""
        exe = self.gpu_exe_edit.text().strip()
        if not exe:
            self._log("请选择 GPU 目标程序")
            self._set_status("请选择 GPU 目标程序")
            return
        args = self.gpu_args_edit.text().strip()
        frames = int(self.gpu_frames_spin.value())
        timeout = float(self.gpu_timeout_spin.value())
        self._gpu_in_flight = True
        self._gpu_failure_logged = False
        cancel_event = threading.Event()
        self._gpu_cancel_event = cancel_event
        self._update_gpu_controls()
        self._set_status("正在执行 GPU 抓帧…")
        self._log("GPU 抓帧开始: {}".format(exe))
        service = self._service
        gpu_options = {
            "attach_last_report": bool(self.gpu_attach_last_check.isChecked())
        }

        def task():
            if self._closed or getattr(service, "is_closed", False):
                raise RuntimeError("DesktopService is closed")
            call = getattr(service, "gpu_capture_desktop_frame", None)
            if callable(call):
                return call(
                    exe,
                    args=args,
                    frames=frames,
                    timeout=timeout,
                    options=dict(gpu_options),
                    cancel_event=cancel_event,
                )
            core = getattr(service, "core", None)
            core_call = getattr(core, "gpu_capture_desktop_frame", None)
            if not callable(core_call):
                raise RuntimeError("GPU capture is unavailable")
            return core_call(
                exe,
                args=args,
                frames=frames,
                timeout=timeout,
                options=dict(gpu_options),
                cancel_event=cancel_event,
            )

        worker = self._run_worker(
            task,
            on_result=self._on_gpu_capture_result,
            on_error=self._on_gpu_capture_error,
        )
        if worker is None:
            self._finish_gpu_capture()

    def _gpu_capture_android(self):
        """Restart the selected Android app under the GPU layer and arm capture."""
        platform = self.current_platform()
        if platform != "Android":
            self._log("GPU 抓帧仅支持 Android 应用或 Windows 本地程序")
            self._set_status("当前平台不支持 Android GPU 抓帧")
            return
        if not self._gpu_android_capable():
            self._log("[错误] 当前服务不支持 Android GPU 抓帧")
            self._set_status("Android GPU 抓帧不可用")
            return
        device = self.current_device()
        package = self.selected_package()
        if not device:
            self._log("请先选择 Android 设备")
            self._set_status("请先选择 Android 设备")
            return
        if not package:
            self._log("请先选择应用包名")
            self._set_status("请先选择应用包名")
            return
        api = str(self.gpu_api_combo.currentData() or "auto")
        api_label = "自动检测" if api == "auto" else api.upper()
        frames = int(self.gpu_frames_spin.value())
        self._gpu_in_flight = True
        self._gpu_armed = False
        self._gpu_triggered = False
        self._gpu_trigger_in_flight = False
        self._gpu_detected_api = ""
        self._gpu_failure_logged = False
        cancel_event = threading.Event()
        self._gpu_cancel_event = cancel_event
        self._update_gpu_controls()
        self._set_status("正在重启应用并准备抓帧…")
        if self._service_is_active():
            self._log("提示: Android GPU 抓帧会重启所选应用，Unity 将自动重连")
        self._log(
            "GPU 抓帧准备: {} · {} · {}（将重启应用以加载 GPU 层）".format(
                package, device, api_label
            )
        )
        service = self._service
        gpu_timing = bool(self.gpu_timing_check.isChecked())
        gpu_options = {
            "attach_last_report": bool(self.gpu_attach_last_check.isChecked()),
            "gpu_timing": gpu_timing,
        }
        if gpu_timing:
            self._log("已开启逐Draw GPU计时：抓帧结果将包含每个 draw 的 GPU 执行时间")

        def task():
            if self._closed or getattr(service, "is_closed", False):
                raise RuntimeError("DesktopService is closed")
            kwargs = {
                "api": api,
                "frames": frames,
                "timeout": 300.0,
                "wait_trigger": True,
                "trigger_delay_ms": -1,
                "manual_trigger": True,
                "options": dict(gpu_options),
                "cancel_event": cancel_event,
            }
            call = getattr(service, "gpu_capture_android_frame", None)
            if callable(call):
                return call(platform, device, package, **kwargs)
            core = getattr(service, "core", None)
            core_call = getattr(core, "gpu_capture_android_frame", None)
            if not callable(core_call):
                raise RuntimeError("Android GPU capture is unavailable")
            return core_call(platform, device, package, **kwargs)

        worker = self._run_worker(
            task,
            on_result=self._on_gpu_capture_result,
            on_error=self._on_gpu_capture_error,
        )
        if worker is None:
            self._finish_gpu_capture()

    def gpu_trigger_capture(self):
        """Trigger the armed Android GPU capture for the current screen."""
        if self._reject_if_closed():
            return
        if (
            not self._gpu_in_flight
            or not self._gpu_armed
            or self._gpu_trigger_in_flight
        ):
            return
        self._gpu_trigger_in_flight = True
        self._update_gpu_controls()
        self._log("正在抓取当前帧…")
        self._set_status("正在抓取当前帧…")
        service = self._service

        def task():
            if self._closed or getattr(service, "is_closed", False):
                raise RuntimeError("DesktopService is closed")
            call = getattr(service, "gpu_trigger_android_capture", None)
            if callable(call):
                return call()
            core = getattr(service, "core", None)
            core_call = getattr(core, "gpu_trigger_android_capture", None)
            if not callable(core_call):
                raise RuntimeError("Android GPU trigger is unavailable")
            return core_call()

        worker = self._run_worker(
            task,
            on_result=self._on_gpu_trigger_result,
            on_error=self._on_gpu_trigger_error,
        )
        if worker is None:
            self._gpu_trigger_in_flight = False
            self._update_gpu_controls()

    def _on_gpu_trigger_result(self, _result):
        if self._closed:
            return
        self._gpu_trigger_in_flight = False
        self._log("已触发抓取当前帧")
        if not self._gpu_in_flight:
            # The capture may already have completed on another worker thread;
            # never overwrite its final status with a stale "capturing" state.
            self._update_gpu_controls()
            return
        self._gpu_triggered = True
        self._set_status("正在抓取当前帧…")
        self._update_gpu_controls()

    def _on_gpu_trigger_error(self, message):
        if self._closed:
            return
        self._gpu_trigger_in_flight = False
        if not self._gpu_in_flight:
            self._update_gpu_controls()
            return
        self._log("[错误] 触发抓取失败: {}".format(message))
        self._set_status("触发抓取失败")
        self._update_gpu_controls()

    def cancel_gpu_capture(self):
        """Request cooperative cancellation of the in-flight capture."""
        if self._reject_if_closed():
            return
        if self._unified_in_flight:
            event = self._unified_cancel_event
            if event is None or event.is_set():
                return
            event.set()
            self.gpu_cancel_button.setEnabled(False)
            self._log("正在取消严格综合抓帧…")
            self._set_status("正在取消严格综合抓帧…")
            return
        event = self._gpu_cancel_event
        if not self._gpu_in_flight or event is None or event.is_set():
            return
        event.set()
        self.gpu_cancel_button.setEnabled(False)
        self._log("正在取消 GPU 抓帧…")
        self._set_status("正在取消 GPU 抓帧…")

    def _finish_gpu_capture(self):
        self._gpu_in_flight = False
        self._gpu_armed = False
        self._gpu_triggered = False
        self._gpu_trigger_in_flight = False
        self._gpu_detected_api = ""
        self._gpu_cancel_event = None
        self._update_gpu_controls()

    def _on_gpu_capture_result(self, capture):
        if self._closed:
            return
        self._finish_gpu_capture()
        self._gpu_failure_logged = False
        if capture is None:
            self._log("GPU 抓帧结果为空")
            self._set_status("GPU 抓帧无结果")
            return
        capture_dir = self._field(capture, "capture_dir", "")
        api = self._field(capture, "api", "")
        summary = self._field(capture, "summary", {})
        scene = self._field(capture, "scene", "")
        archive_dir = self._field(capture, "archive_dir", "")
        parts = ["GPU 抓帧完成"]
        exe = self._field(capture, "exe", "")
        args = self._field(capture, "args", "")
        if api in ("vulkan", "gles") and exe:
            target = "{}/{}".format(exe, args) if args else str(exe)
            parts.append("目标: {}".format(target))
        if capture_dir:
            parts.append("目录: {}".format(capture_dir))
        if scene:
            parts.append("报告: {}".format(scene))
        if api:
            parts.append("API: {}".format(api))
        if isinstance(summary, dict):
            if summary.get("event_count") is not None:
                parts.append("事件: {}".format(summary.get("event_count")))
            if summary.get("draw_count") is not None:
                parts.append("Draw: {}".format(summary.get("draw_count")))
        if archive_dir:
            parts.append("归档: {}".format(archive_dir))
        self._log(" · ".join(parts))
        self._set_status("GPU 抓帧完成")
        try:
            self.gpu_detail.set_capture(capture)
            self.gpu_detail.setHidden(False)
        except Exception:
            logger.exception("failed to display GPU capture result")

    def _on_gpu_capture_error(self, message):
        if self._closed:
            return
        self._finish_gpu_capture()
        if not self._gpu_failure_logged:
            self._gpu_failure_logged = True
            self._log("[错误] GPU 抓帧失败: {}".format(message))
        self._set_status("GPU 抓帧失败")
        try:
            self.gpu_detail.show_error(str(message))
            self.gpu_detail.setHidden(False)
        except Exception:
            logger.exception("failed to display GPU capture error")

    # ------------------------------------------------ strict unified capture

    def unified_capture(self):
        """Arm the strict unified capture (restarts the app under GPU layer)."""
        if self._reject_if_closed():
            return
        if self._gpu_in_flight or self._unified_in_flight:
            return
        if self.current_platform() != "Android":
            self._log("严格综合抓帧仅支持 Android 应用")
            self._set_status("当前平台不支持严格综合抓帧")
            return
        if not self._unified_supported():
            self._log("[错误] 当前服务不支持严格综合抓帧")
            self._set_status("严格综合抓帧不可用")
            return
        if not self._unity_capable() or not self.unity_switch.isChecked():
            self._log(
                "严格综合抓帧需要先启用 Unity Profiler 并连接 PerfCattle Helper"
            )
            self._set_status("需要 Unity Helper")
            return
        device = self.current_device()
        package = self.selected_package()
        if not device or not package:
            self._log("请先选择 Android 设备与应用包名")
            self._set_status("请先选择设备和应用")
            return
        api = str(self.gpu_api_combo.currentData() or "auto")
        api_label = "自动检测" if api == "auto" else api.upper()
        self._unified_in_flight = True
        self._unified_armed = False
        self._unified_triggered = False
        self._unified_trigger_in_flight = False
        self._unified_failure_logged = False
        self._unified_mode = "strict_single_step"
        cancel_event = threading.Event()
        self._unified_cancel_event = cancel_event
        self._update_gpu_controls()
        self._set_status("正在重启应用并准备综合抓帧…")
        if self._service_is_active():
            self._log("提示: 综合抓帧会重启所选应用，Unity 将自动重连")
        self._log(
            "综合抓帧准备: {} · {} · {}（需要 Unity Helper 才执行严格同帧校验；仅单帧）".format(
                package, device, api_label
            )
        )
        service = self._service
        gpu_options = {
            "attach_last_report": bool(self.gpu_attach_last_check.isChecked()),
            "gpu_timing": bool(self.gpu_timing_check.isChecked()),
        }

        def task():
            if self._closed or getattr(service, "is_closed", False):
                raise RuntimeError("DesktopService is closed")
            kwargs = {
                "api": api,
                "timeout": 30.0,
                "options": dict(gpu_options),
                "cancel_event": cancel_event,
            }
            call = getattr(service, "unified_android_frame_capture", None)
            if callable(call):
                return call("Android", device, package, **kwargs)
            core = getattr(service, "core", None)
            core_call = getattr(core, "unified_android_frame_capture", None)
            if not callable(core_call):
                raise RuntimeError("Android unified capture is unavailable")
            return core_call("Android", device, package, **kwargs)

        worker = self._run_worker(
            task,
            on_result=self._on_unified_capture_result,
            on_error=self._on_unified_capture_error,
        )
        if worker is None:
            self._finish_unified()

    def unified_trigger_capture(self):
        """Trigger the armed strict unified capture for the current frame."""
        if self._reject_if_closed():
            return
        if (
            not self._unified_in_flight
            or not self._unified_armed
            or self._unified_trigger_in_flight
        ):
            return
        self._unified_trigger_in_flight = True
        self._update_gpu_controls()
        self._log("正在执行严格综合抓帧…")
        self._set_status("正在执行严格综合抓帧…")
        service = self._service

        def task():
            if self._closed or getattr(service, "is_closed", False):
                raise RuntimeError("DesktopService is closed")
            call = getattr(service, "unified_trigger_android_capture", None)
            if callable(call):
                return call()
            core = getattr(service, "core", None)
            core_call = getattr(core, "unified_trigger_android_capture", None)
            if not callable(core_call):
                raise RuntimeError("Android unified trigger is unavailable")
            return core_call()

        worker = self._run_worker(
            task,
            on_result=self._on_unified_trigger_result,
            on_error=self._on_unified_trigger_error,
        )
        if worker is None:
            self._unified_trigger_in_flight = False
            self._update_gpu_controls()

    def _on_unified_trigger_result(self, _result):
        if self._closed:
            return
        self._unified_trigger_in_flight = False
        if not self._unified_in_flight:
            self._update_gpu_controls()
            return
        self._unified_triggered = True
        self._set_status("正在执行{}…".format(self._unified_mode_label()))
        self._update_gpu_controls()

    def _on_unified_trigger_error(self, message):
        if self._closed:
            return
        self._unified_trigger_in_flight = False
        if not self._unified_failure_logged:
            self._unified_failure_logged = True
            self._log("[错误] 严格综合抓帧触发失败: {}".format(message))
        self._set_status("严格综合抓帧失败")
        self._update_gpu_controls()

    def _finish_unified(self):
        self._unified_in_flight = False
        self._unified_armed = False
        self._unified_triggered = False
        self._unified_trigger_in_flight = False
        self._unified_cancel_event = None
        self._unified_mode = "strict_single_step"
        self._update_gpu_controls()

    def _unified_mode_label(self):
        return (
            "普通综合抓帧"
            if self._unified_mode == "normal_trigger_window"
            else "严格综合抓帧"
        )

    def _on_unified_capture_result(self, result):
        if self._closed:
            return
        self._finish_unified()
        if not isinstance(result, dict) or result.get("status") != 1:
            message = (
                result.get("msg") if isinstance(result, dict) else str(result)
            ) or "未知错误"
            if not self._unified_failure_logged:
                self._unified_failure_logged = True
                self._log("[错误] 严格综合抓帧失败: {}".format(message))
            self._set_status("严格综合抓帧失败")
            return
        sync = result.get("sync") if isinstance(result.get("sync"), dict) else {}
        unity_sync = sync.get("unity") if isinstance(sync.get("unity"), dict) else {}
        gpu_sync = sync.get("gpu") if isinstance(sync.get("gpu"), dict) else {}
        is_exact = sync.get("status") == "exact"
        title = "严格综合抓帧完成" if is_exact else "普通综合抓帧完成（未严格同帧校验）"
        parts = [title]
        if result.get("scene"):
            parts.append("报告: {}".format(result.get("scene")))
        if result.get("name"):
            parts.append("综合帧: {}".format(result.get("name")))
        if unity_sync.get("frame_hash") is not None:
            parts.append("Unity frame_hash: {}".format(unity_sync.get("frame_hash")))
        if gpu_sync.get("frame_index") is not None:
            parts.append("GPU frame: #{}".format(gpu_sync.get("frame_index")))
        if result.get("api"):
            parts.append("API: {}".format(result.get("api")))
        self._log(" · ".join(parts))
        if not is_exact and sync.get("reason"):
            self._log("说明: {}".format(sync.get("reason")))
        self._set_status(title)
        self._refresh_unity_captures()

    def _on_unified_capture_error(self, message):
        if self._closed:
            return
        self._finish_unified()
        message = str(message or "").strip() or "未知错误"
        if not self._unified_failure_logged:
            self._unified_failure_logged = True
            self._log("[错误] 严格综合抓帧失败: {}".format(message))
        self._set_status("严格综合抓帧失败")

    # ----------------------------------------------------------------- events

    @staticmethod
    def _unpack_event(event):
        if isinstance(event, dict):
            kind = event.get("kind") or event.get("type") or ""
            payload = event.get("payload")
            if not isinstance(payload, dict):
                payload = {
                    key: value
                    for key, value in event.items()
                    if key not in ("kind", "type", "payload")
                }
        else:
            kind = getattr(event, "kind", "") or ""
            payload = getattr(event, "payload", None)
            if not isinstance(payload, dict):
                payload = {}
        return str(kind), payload

    @staticmethod
    def _format_payload(payload):
        if not payload:
            return "{}"
        return ", ".join("{}={}".format(k, payload[k]) for k in payload)

    def _on_event(self, event):
        if not self._events_enabled:
            return
        kind, payload = self._unpack_event(event)
        if kind == "metric":
            name = payload.get("metric")
            if name:
                self.metric_grid.update_metric(name, payload)
                self.live_charts.update_metric(name, payload)
                self._apply_metric_threshold(name, payload)
        elif kind == "error":
            if (
                payload.get("scope") == "unity"
                and payload.get("action") == "frame_debugger_capture"
                and self._unity_failure_logged
            ):
                return
            if (
                payload.get("scope") == "gpu"
                and self._gpu_failure_logged
                and self._gpu_in_flight
            ):
                return
            if (
                payload.get("scope") == "unified"
                and self._unified_failure_logged
                and self._unified_in_flight
            ):
                return
            scope = payload.get("scope")
            message = (
                payload.get("message")
                or payload.get("error")
                or "未知错误"
            )
            prefix = "[错误]" if not scope else "[错误:{}]".format(scope)
            self._log("{} {}".format(prefix, message))
        elif kind == "capture_progress":
            scope = payload.get("scope")
            if scope == "gpu":
                self._on_gpu_capture_progress(payload)
            elif scope == "unified":
                self._on_unified_capture_progress(payload)
            else:
                self._on_capture_progress(payload)
        elif kind == "unity_status":
            self._log("Unity 状态: {}".format(self._format_payload(payload)))
        elif kind == "report_complete":
            scene = payload.get("scene")
            if not scene:
                report = payload.get("report")
                if isinstance(report, dict):
                    scene = report.get("scene")
                elif report is not None:
                    scene = getattr(report, "scene", "")
            text = "报告已完成: {}".format(scene) if scene else "报告已完成"
            self._log(text)
            self._set_status(text)
        else:
            self._log("事件 {}: {}".format(kind, self._format_payload(payload)))

    def _rearm_unity_after_gpu_capture(self):
        """Reconnect Unity after Android GPU capture restarted the app."""
        if self._closed or not self.unity_switch.isChecked():
            return
        if self.current_platform() != "Android" or not self._unity_capable():
            return
        self._unity_connected = False
        self._unity_recording = False
        self._unity_target_key = None
        self._set_unity_status("正在连接…", "busy")
        self._log("Android GPU 抓帧已重启应用，正在重新连接 Unity…")
        service = self._service
        active = self._service_is_active()
        self._unity_arm_in_flight = True

        def task():
            disarm = getattr(service, "unity_disarm", None)
            if callable(disarm):
                try:
                    disarm(stop=True, discard=not active)
                except Exception:
                    logger.debug(
                        "failed to release Unity after GPU capture",
                        exc_info=True,
                    )
            return True

        def on_disarmed(_result):
            self._unity_arm_in_flight = False
            if (
                not self._closed
                and self.unity_switch.isChecked()
                and self.current_platform() == "Android"
            ):
                self._maybe_arm_unity(fresh=True, allow_active=True)

        def on_error(_message):
            self._unity_arm_in_flight = False
            if not self._closed:
                self._set_unity_status("连接失败", "error")
                self._log("[错误] Unity 重连失败")

        worker = self._run_worker(
            task,
            on_result=on_disarmed,
            on_error=on_error,
        )
        if worker is None:
            self._unity_arm_in_flight = False

    def _on_gpu_capture_progress(self, payload):
        phase = str(payload.get("phase") or "")
        label = payload.get("action") or "gpu_capture"
        if phase == "started":
            if payload.get("manual_trigger"):
                self._set_status("正在重启应用…")
            else:
                self._set_status("GPU 抓帧中…")
        elif phase == "armed":
            self._gpu_armed = True
            detected_api = str(payload.get("api") or "").strip().lower()
            api_source = str(payload.get("api_source") or "").strip().lower()
            correction = str(payload.get("api_correction_from") or "").strip().lower()
            if detected_api in ("vulkan", "gles"):
                self._gpu_detected_api = detected_api
                if correction and correction != detected_api:
                    self._log(
                        "检测到应用实际使用 {}，已自动改用 {}（原选择 {}）".format(
                            detected_api.upper(),
                            detected_api.upper(),
                            correction.upper(),
                        )
                    )
                    index = self.gpu_api_combo.findData(detected_api)
                    if index >= 0:
                        self.gpu_api_combo.setCurrentIndex(index)
                elif api_source in ("detected", "remembered"):
                    self._log("已识别图形 API: {}".format(detected_api.upper()))
                else:
                    self._log("图形 API: {}".format(detected_api.upper()))
            self._update_gpu_controls()
            self._log("应用已重启，等待抓帧：请进入目标画面后点击「② 抓取当前帧」")
            self._set_status("等待抓帧")
            self._rearm_unity_after_gpu_capture()
            QTimer.singleShot(1500, self._refresh_processes_after_gpu_restart)
        elif phase == "triggering":
            self._gpu_triggered = True
            self._gpu_armed = False
            self._update_gpu_controls()
            self._set_status("正在抓取当前帧…")
        elif phase == "triggered":
            frames = payload.get("frames", 1)
            self._gpu_triggered = True
            self._update_gpu_controls()
            self._log("GPU 抓帧已触发 (frames={})".format(frames))
            self._set_status("GPU 抓帧中…")
        elif phase == "completed":
            self._set_status("GPU 抓帧完成")
        elif phase == "archived":
            scene = payload.get("scene")
            name = payload.get("name")
            detail = str(scene or "")
            if name:
                detail = "{} / {}".format(detail, name) if detail else str(name)
            self._log("GPU 抓帧已归档: {}".format(detail))
            if scene:
                self._set_status("GPU 抓帧完成 · {}".format(scene))
        elif phase == "failed":
            error = payload.get("error") or payload.get("message") or ""
            if not self._gpu_failure_logged:
                self._gpu_failure_logged = True
                self._log("[错误] GPU 抓帧失败: {}".format(error))
            self._set_status("GPU 抓帧失败")
        elif phase == "relaunched":
            self._log("GPU 抓帧完成后已重新启动应用")
            self._rearm_unity_after_gpu_capture()
            QTimer.singleShot(1500, self._refresh_processes_after_gpu_restart)
        else:
            self._log("{}: {}".format(label, self._format_payload(payload)))
            self._set_status("GPU 抓帧")

    def _on_unified_capture_progress(self, payload):
        phase = str(payload.get("phase") or "")
        if phase == "started":
            self._unified_mode = "strict_single_step"
            self._set_status("正在重启应用并准备综合抓帧…")
        elif phase == "armed":
            self._unified_armed = True
            helper_available = payload.get("helper_available")
            helper_reason = str(payload.get("helper_reason") or "")
            if helper_available is False:
                self._log(
                    "提示: 触发时将检查 PerfCattle Helper；不可用时自动切换为"
                    "普通综合抓帧（不保证严格同帧）"
                )
            self._update_gpu_controls()
            self._log(
                "应用已重启，等待综合抓帧：进入目标画面后点击"
                "「② 综合抓取当前帧」"
            )
            self._set_status("等待综合抓帧")
            self._rearm_unity_after_gpu_capture()
            QTimer.singleShot(1500, self._refresh_processes_after_gpu_restart)
        elif phase == "triggering":
            self._unified_armed = False
            self._unified_triggered = True
            self._update_gpu_controls()
            self._set_status("正在执行严格综合抓帧…")
        elif phase == "fallback_normal":
            self._unified_mode = "normal_trigger_window"
            reason = str(
                payload.get("reason")
                or payload.get("helper_reason")
                or "PerfCattle Helper 不可用"
            )
            self._log(
                "未检测到可用的 PerfCattle Helper，已切换为普通综合抓帧"
                "（不保证严格同帧）: {}".format(reason)
            )
            self._set_status("正在执行普通综合抓帧…")
        elif phase in (
            "unity_paused",
            "frame_step_started",
            "frame_step_confirmed",
            "gpu_captured",
            "frame_debugger_captured",
            "validating_exact_match",
            "validating_normal_match",
        ):
            self._set_status("{}中…".format(self._unified_mode_label()))
        elif phase == "archived":
            scene = payload.get("scene")
            name = payload.get("name")
            detail = " / ".join(
                str(value) for value in (scene, name) if value
            )
            self._log("综合抓帧已归档: {}".format(detail or "完成"))
            if scene:
                self._set_status(
                    "{}完成 · {}".format(self._unified_mode_label(), scene)
                )
        elif phase == "failed":
            error = (
                payload.get("error")
                or payload.get("message")
                or payload.get("code")
                or "未知错误"
            )
            if not self._unified_failure_logged:
                self._unified_failure_logged = True
                self._log("[错误] 严格综合抓帧失败: {}".format(error))
            self._set_status("严格综合抓帧失败")
        elif phase == "relaunched":
            self._log("综合抓帧后已重新启动应用")
            self._rearm_unity_after_gpu_capture()
            QTimer.singleShot(1500, self._refresh_processes_after_gpu_restart)

    def _on_capture_progress(self, payload):
        phase = str(payload.get("phase") or "")
        action = payload.get("action")
        label = (
            "FrameDebugger 抓帧"
            if action in (None, "", "frame_debugger_capture")
            else str(action)
        )
        if phase == "started":
            frames = payload.get("frames", 1)
            if not self._unity_started_logged:
                self._log("{}开始 (frames={})".format(label, frames))
            self._unity_started_logged = True
            self._set_status("{}中…".format(label))
        elif phase == "completed":
            self._unity_terminal = True
            result = payload.get("result")
            if payload.get("success", True):
                detail = ""
                if isinstance(result, dict):
                    pieces = []
                    name = result.get("name") or result.get("msg")
                    if name:
                        pieces.append(str(name))
                    frames = result.get("frames") or payload.get("frames")
                    if frames and int(frames) > 1:
                        pieces.append("{} 帧".format(frames))
                    events = result.get("event_count")
                    if events is not None:
                        pieces.append("{} 个事件".format(events))
                    warning = result.get("warning")
                    if warning:
                        pieces.append("警告: {}".format(warning))
                    detail = " · " + " · ".join(pieces) if pieces else ""
                self._log("{}完成{}".format(label, detail))
                self._set_status("抓帧完成")
                self._refresh_unity_captures()
            else:
                self._unity_failure_logged = True
                if isinstance(result, dict):
                    message = result.get("msg") or result.get("error") or result
                    frames = result.get("frames") or payload.get("frames") or 1
                    self._log(
                        "{}失败 ({} 帧): {}".format(label, frames, message)
                    )
                else:
                    error = payload.get("error") or result
                    self._log("{}失败: {}".format(label, error))
                self._set_status("抓帧失败")
        elif phase == "failed":
            self._unity_terminal = True
            self._unity_failure_logged = True
            error = payload.get("error") or payload.get("message") or ""
            self._log("{}失败: {}".format(label, error))
            self._set_status("抓帧失败")
        else:
            self._log("{}: {}".format(label, self._format_payload(payload)))
            self._set_status(label)

    # ---------------------------------------------------------------- closing

    @property
    def is_closed(self):
        return self._closed

    def mark_closed(self):
        """Mark the page closed and stop listening to bridge events.

        Queued worker result/error slots then ignore late results.
        """
        self._closed = True
        self._cancel_process_poll()
        try:
            self._duration_timer.stop()
        except Exception:
            pass
        try:
            self._ios_deps_poll_timer.stop()
        except Exception:
            pass
        self._stop_unity_stats_timer()
        try:
            self._logcat_controller.stop()
        except Exception:
            pass
        event = self._gpu_cancel_event
        if event is not None:
            try:
                event.set()
            except Exception:
                pass
        self.disconnect_events()

    def close(self):
        self.mark_closed()
        return super().close()

    def closeEvent(self, event):
        self.mark_closed()
        super().closeEvent(event)
