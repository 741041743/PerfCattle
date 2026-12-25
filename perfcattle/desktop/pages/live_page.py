"""Live capture page: device selection, APM start/stop, metric cards and logs."""
from __future__ import annotations

import threading

from logzero import logger
from PySide6.QtCore import QThreadPool, QTimer, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from perfcattle.application.models import CaptureOptions
from perfcattle.core.settings_cache import ApmSettingsCache
from perfcattle.desktop import icons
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
from perfcattle.desktop.widgets.gpu_capture_detail import GpuCaptureDetail
from perfcattle.desktop.widgets.log_panel import LogPanel
from perfcattle.desktop.widgets.metric_grid import MetricGrid
from perfcattle.desktop.widgets.searchable_combo import SearchableComboBox
from perfcattle.desktop.workers import ServiceWorker, format_exception

PLATFORMS = ("Android", "iOS")


class LivePage(QWidget):
    """Live collection page driven by a :class:`DesktopService` bridge.

    All service calls run on a worker thread; results arrive through Qt signals
    and are applied on the GUI thread. Facade events (metrics, errors,
    capture progress, report completion) are likewise delivered via the
    bridge's ``eventReceived`` signal.
    """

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
        self._gpu_failure_logged = False
        self._gpu_cancel_event = None

        self._build_ui()
        self._connect_controls()
        self._connect_service()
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

        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(8)
        status_row.addWidget(self.process_status_label)
        status_row.addStretch(1)
        card_layout.addLayout(status_row)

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
            target_card,
        )
        self.unity_button.setObjectName("unityFrameButton")
        self.unity_button.setMinimumHeight(34)

        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(8)
        action_row.addWidget(self.start_button)
        action_row.addWidget(self.stop_button)
        action_row.addWidget(self.unity_button)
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

        # --- desktop GPU capture card ---------------------------------------
        gpu_panel = Card(content)
        gpu_panel.setObjectName("liveGpuPanel")
        gpu_layout = gpu_panel.layout()
        gpu_layout.addWidget(
            section_header(
                "GPU 抓帧",
                "捕获本地 D3D11 / D3D12 程序帧数据并导出回放文件",
                parent=gpu_panel,
            )
        )

        self.gpu_exe_edit = QLineEdit(gpu_panel)
        self.gpu_exe_edit.setObjectName("gpuExeEdit")
        self.gpu_exe_edit.setPlaceholderText("目标程序路径 (.exe)")
        self.gpu_browse_button = QPushButton(
            icons.icon("folder", COLORS["text_secondary"], 15), "浏览", gpu_panel
        )
        self.gpu_browse_button.setObjectName("gpuBrowseButton")
        self.gpu_args_edit = QLineEdit(gpu_panel)
        self.gpu_args_edit.setObjectName("gpuArgsEdit")
        self.gpu_args_edit.setPlaceholderText("启动参数 (可选)")
        self.gpu_frames_spin = QSpinBox(gpu_panel)
        self.gpu_frames_spin.setObjectName("gpuFramesSpin")
        self.gpu_frames_spin.setRange(1, 120)
        self.gpu_frames_spin.setValue(1)
        self.gpu_timeout_spin = QDoubleSpinBox(gpu_panel)
        self.gpu_timeout_spin.setObjectName("gpuTimeoutSpin")
        self.gpu_timeout_spin.setRange(0.1, 300.0)
        self.gpu_timeout_spin.setDecimals(1)
        self.gpu_timeout_spin.setSingleStep(0.5)
        self.gpu_timeout_spin.setValue(10.0)
        self.gpu_timeout_spin.setSuffix(" s")
        self.gpu_capture_button = QPushButton(
            icons.icon("gpu", COLORS["text_secondary"], 15), "GPU 抓帧", gpu_panel
        )
        self.gpu_capture_button.setObjectName("gpuCaptureButton")
        self.gpu_capture_button.setMinimumHeight(32)
        self.gpu_cancel_button = QPushButton("取消抓帧", gpu_panel)
        self.gpu_cancel_button.setObjectName("gpuCancelButton")
        set_variant(self.gpu_cancel_button, "danger")
        self.gpu_cancel_button.setEnabled(False)

        def gpu_label(text):
            label = QLabel(text, gpu_panel)
            label.setProperty("role", "fieldLabel")
            return label

        gpu_row1 = QHBoxLayout()
        gpu_row1.setContentsMargins(0, 0, 0, 0)
        gpu_row1.setSpacing(8)
        gpu_row1.addWidget(gpu_label("GPU 目标"))
        gpu_row1.addWidget(self.gpu_exe_edit, 2)
        gpu_row1.addWidget(self.gpu_browse_button)
        gpu_row1.addSpacing(8)
        gpu_row1.addWidget(gpu_label("参数"))
        gpu_row1.addWidget(self.gpu_args_edit, 1)
        gpu_layout.addLayout(gpu_row1)

        gpu_row2 = QHBoxLayout()
        gpu_row2.setContentsMargins(0, 0, 0, 0)
        gpu_row2.setSpacing(8)
        gpu_row2.addWidget(gpu_label("帧数"))
        gpu_row2.addWidget(self.gpu_frames_spin)
        gpu_row2.addSpacing(8)
        gpu_row2.addWidget(gpu_label("超时"))
        gpu_row2.addWidget(self.gpu_timeout_spin)
        gpu_row2.addSpacing(8)
        gpu_row2.addWidget(self.gpu_capture_button)
        gpu_row2.addWidget(self.gpu_cancel_button)
        gpu_row2.addStretch(1)
        gpu_layout.addLayout(gpu_row2)

        self.gpu_detail = GpuCaptureDetail(gpu_panel)
        self.gpu_detail.setObjectName("liveGpuDetail")
        self.gpu_detail.setHidden(True)
        gpu_layout.addWidget(self.gpu_detail)
        root.addWidget(gpu_panel)

        # --- runtime log -----------------------------------------------------
        self.log_panel = LogPanel(content)
        self.log_panel.setMinimumHeight(190)
        root.addWidget(self.log_panel)

        scroll.setWidget(content)

    def _connect_controls(self):
        self.refresh_button.clicked.connect(self.refresh_devices)
        self.start_button.clicked.connect(self.start_capture)
        self.stop_button.clicked.connect(self.stop_capture)
        self.unity_button.clicked.connect(self.capture_unity_frame)
        self.gpu_browse_button.clicked.connect(self.browse_gpu_exe)
        self.gpu_capture_button.clicked.connect(self.gpu_capture)
        self.gpu_cancel_button.clicked.connect(self.cancel_gpu_capture)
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
        self.log_panel.append(message)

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
        try:
            self._service.save_selection(
                platform,
                device,
                package_name=package,
                process_name=process,
            )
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

    def _on_devices_error(self, message):
        self._set_status("获取设备失败")
        self._log("[错误] 获取设备失败: {}".format(message))

    def _start_device_flow(self, device, *, preserve_package=False):
        self._cancel_process_poll()
        if not preserve_package:
            self._active_package = ""
            self._clear_packages()
        self._clear_process_ui()
        if not device:
            self._set_process_status("")
            return
        self._set_process_status("正在读取应用列表…")
        self._load_packages(device)

    def _on_device_changed(self, _index):
        if self._syncing or self._closed:
            return
        self._start_device_flow(self.current_device())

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
        self._log("发现 {} 个应用".format(len(items)))

    def _on_packages_error(self, message):
        self._clear_packages()
        self._clear_process_ui()
        self._active_package = ""
        self._set_process_status("应用列表获取失败")
        self._set_status("获取应用列表失败")
        self._log("[错误] 获取应用列表失败: {}".format(message))

    # ----------------------------------------------------- package/process UX

    def _set_process_status(self, text):
        self.process_status_label.setText(str(text or ""))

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

        def task():
            try:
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
        if preferred_process and preferred_process in items:
            selected = preferred_process
        else:
            for candidate in items:
                name = candidate.split(":", 1)[1] if ":" in candidate else candidate
                if name == package:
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
        self._set_process_status("{} 个进程".format(len(items)))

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

        self._cancel_process_poll()
        self._remember_selection(package=package, process=process or "")
        self._start_in_flight = True
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        self._set_status("正在启动采集…")
        self._log(
            "开始采集: {} @ {} ({})".format(package, device, platform)
        )

        options = CaptureOptions(
            platform=platform,
            device=device,
            package=package,
            process=process,
        )
        service = self._service

        def task():
            if getattr(service, "is_closed", False):
                raise RuntimeError("DesktopService is closed")
            target = service.select_target(
                platform=platform,
                device=device,
                package=package,
                process=process,
            )
            if getattr(service, "is_closed", False):
                raise RuntimeError("DesktopService is closed")
            session = service.start_apm(options)
            return target, session

        worker = self._run_worker(
            task,
            on_result=self._on_capture_started,
            on_error=self._on_start_error,
        )
        if worker is None:
            self._start_in_flight = False
            self._set_running(self._service_is_active())

    def _on_capture_started(self, result):
        if self._closed:
            return
        self._start_in_flight = False
        target = None
        session = result
        if isinstance(result, (tuple, list)) and len(result) == 2:
            target, session = result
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
        self._set_status("采集中")
        self._set_running(True)

    def _on_start_error(self, message):
        if self._closed:
            return
        self._start_in_flight = False
        self._log("[错误] 开始采集失败: {}".format(message))
        self._set_status("开始采集失败")
        self._set_running(self._service_is_active())

    def stop_capture(self):
        """Stop the active APM capture in a worker and archive the report."""
        if self._reject_if_closed():
            return
        if self._stop_in_flight:
            return
        self._stop_in_flight = True
        self.stop_button.setEnabled(False)
        self._set_status("正在停止采集…")
        self._log("停止采集…")
        worker = self._run_worker(
            self._service.stop_apm,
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
        scene = self._field(report, "scene", "")
        if scene:
            self._log("采集已停止，报告: {}".format(scene))
            self._set_status("采集已停止 · {}".format(scene))
        else:
            self._log("采集已停止")
            self._set_status("采集已停止")
        self._set_running(self._service_is_active())

    def _on_stop_error(self, message):
        if self._closed:
            return
        self._stop_in_flight = False
        self._log("[错误] 停止采集失败: {}".format(message))
        self._set_status("停止采集失败")
        self._set_running(self._service_is_active())

    def capture_unity_frame(self):
        """Trigger Unity FrameDebugger capture through the application facade."""
        if self._reject_if_closed():
            return
        if self._unity_in_flight:
            return
        self._unity_in_flight = True
        self._unity_started_logged = True
        self._unity_terminal = False
        self._unity_failure_logged = False
        self.unity_button.setEnabled(False)
        self._set_status("正在抓取 Unity 帧…")
        self._log("FrameDebugger 抓帧开始")
        worker = self._run_worker(
            self._service.capture_unity_frame,
            kwargs={"frames": 1, "timeout": 10},
            on_result=self._on_unity_frame_result,
            on_error=self._on_unity_error,
        )
        if worker is None:
            self._unity_in_flight = False
            self.unity_button.setEnabled(True)

    def _on_unity_frame_result(self, result):
        if self._closed:
            return
        self._unity_in_flight = False
        self.unity_button.setEnabled(True)
        if not self._unity_terminal:
            self._log("FrameDebugger 抓帧结果: {}".format(result))
            self._set_status("抓帧完成")

    def _on_unity_error(self, message):
        if self._closed:
            return
        self._unity_in_flight = False
        self.unity_button.setEnabled(True)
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

    def gpu_capture(self):
        """Run the desktop GPU capture flow in a worker thread."""
        if self._reject_if_closed():
            return
        if self._gpu_in_flight:
            return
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
        self.gpu_capture_button.setEnabled(False)
        self.gpu_cancel_button.setEnabled(True)
        self._set_status("正在执行 GPU 抓帧…")
        self._log("GPU 抓帧开始: {}".format(exe))
        service = self._service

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
                cancel_event=cancel_event,
            )

        worker = self._run_worker(
            task,
            on_result=self._on_gpu_capture_result,
            on_error=self._on_gpu_capture_error,
        )
        if worker is None:
            self._finish_gpu_capture()

    def cancel_gpu_capture(self):
        """Request cooperative cancellation of the in-flight GPU capture."""
        if self._reject_if_closed():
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
        self._gpu_cancel_event = None
        self.gpu_capture_button.setEnabled(True)
        self.gpu_cancel_button.setEnabled(False)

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
            scope = payload.get("scope")
            message = (
                payload.get("message")
                or payload.get("error")
                or "未知错误"
            )
            prefix = "[错误]" if not scope else "[错误:{}]".format(scope)
            self._log("{} {}".format(prefix, message))
        elif kind == "capture_progress":
            if payload.get("scope") == "gpu":
                self._on_gpu_capture_progress(payload)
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

    def _on_gpu_capture_progress(self, payload):
        phase = str(payload.get("phase") or "")
        label = payload.get("action") or "gpu_capture"
        if phase == "started":
            self._set_status("GPU 抓帧中…")
        elif phase == "triggered":
            frames = payload.get("frames", 1)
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
        else:
            self._log("{}: {}".format(label, self._format_payload(payload)))
            self._set_status("GPU 抓帧")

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
            if payload.get("success", True):
                self._log("{}完成".format(label))
                self._set_status("抓帧完成")
            else:
                self._unity_failure_logged = True
                error = payload.get("error") or payload.get("result")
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
