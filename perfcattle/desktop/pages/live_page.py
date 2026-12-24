"""Live capture page: device selection, APM start/stop, metric cards and logs."""
from __future__ import annotations

import threading

from logzero import logger
from PySide6.QtCore import QThreadPool
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QGridLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from perfcattle.application.models import CaptureOptions
from perfcattle.desktop.widgets.gpu_capture_detail import GpuCaptureDetail
from perfcattle.desktop.widgets.log_panel import LogPanel
from perfcattle.desktop.widgets.metric_grid import MetricGrid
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
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        controls = QWidget(self)
        controls.setObjectName("liveControls")
        grid = QGridLayout(controls)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)

        self.platform_combo = QComboBox(controls)
        self.platform_combo.setObjectName("platformCombo")
        self.platform_combo.addItems(list(PLATFORMS))

        self.device_combo = QComboBox(controls)
        self.device_combo.setObjectName("deviceCombo")
        self.device_combo.setMinimumWidth(180)

        self.refresh_button = QPushButton("刷新", controls)
        self.refresh_button.setObjectName("refreshDevicesButton")

        self.package_combo = QComboBox(controls)
        self.package_combo.setObjectName("packageCombo")
        self.package_combo.setEditable(True)
        self.package_combo.setMinimumWidth(220)
        if self.package_combo.lineEdit() is not None:
            self.package_combo.lineEdit().setPlaceholderText("包名 / Bundle ID")

        self.process_edit = QLineEdit(controls)
        self.process_edit.setObjectName("processEdit")
        self.process_edit.setPlaceholderText("可选: pid:进程名")

        grid.addWidget(QLabel("平台", controls), 0, 0)
        grid.addWidget(self.platform_combo, 0, 1)
        grid.addWidget(QLabel("设备", controls), 0, 2)
        grid.addWidget(self.device_combo, 0, 3)
        grid.addWidget(self.refresh_button, 0, 4)
        grid.addWidget(QLabel("包名", controls), 0, 5)
        grid.addWidget(self.package_combo, 0, 6)
        grid.addWidget(QLabel("进程", controls), 0, 7)
        grid.addWidget(self.process_edit, 0, 8)
        grid.setColumnStretch(3, 1)
        grid.setColumnStretch(6, 1)
        grid.setColumnStretch(8, 1)

        self.start_button = QPushButton("开始采集", controls)
        self.start_button.setObjectName("startButton")
        self.stop_button = QPushButton("停止采集", controls)
        self.stop_button.setObjectName("stopButton")
        self.unity_button = QPushButton("FrameDebugger 抓帧", controls)
        self.unity_button.setObjectName("unityFrameButton")
        self.status_label = QLabel("就绪", controls)
        self.status_label.setObjectName("statusLabel")

        buttons = QGridLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setHorizontalSpacing(8)
        buttons.addWidget(self.start_button, 0, 0)
        buttons.addWidget(self.stop_button, 0, 1)
        buttons.addWidget(self.unity_button, 0, 2)
        buttons.addWidget(self.status_label, 0, 3)
        buttons.setColumnStretch(3, 1)
        grid.addLayout(buttons, 1, 0, 1, 9)

        root.addWidget(controls)

        gpu_panel = QWidget(self)
        gpu_panel.setObjectName("liveGpuPanel")
        gpu_grid = QGridLayout(gpu_panel)
        gpu_grid.setContentsMargins(0, 0, 0, 0)
        gpu_grid.setHorizontalSpacing(8)
        gpu_grid.setVerticalSpacing(6)

        self.gpu_exe_edit = QLineEdit(gpu_panel)
        self.gpu_exe_edit.setObjectName("gpuExeEdit")
        self.gpu_exe_edit.setPlaceholderText("目标程序路径 (.exe)")
        self.gpu_browse_button = QPushButton("浏览…", gpu_panel)
        self.gpu_browse_button.setObjectName("gpuBrowseButton")
        self.gpu_args_edit = QLineEdit(gpu_panel)
        self.gpu_args_edit.setObjectName("gpuArgsEdit")
        self.gpu_args_edit.setPlaceholderText("参数 (可选)")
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
        self.gpu_capture_button = QPushButton("GPU 抓帧", gpu_panel)
        self.gpu_capture_button.setObjectName("gpuCaptureButton")
        self.gpu_cancel_button = QPushButton("取消 GPU 抓帧", gpu_panel)
        self.gpu_cancel_button.setObjectName("gpuCancelButton")
        self.gpu_cancel_button.setEnabled(False)

        gpu_grid.addWidget(QLabel("GPU 目标", gpu_panel), 0, 0)
        gpu_grid.addWidget(self.gpu_exe_edit, 0, 1)
        gpu_grid.addWidget(self.gpu_browse_button, 0, 2)
        gpu_grid.addWidget(QLabel("参数", gpu_panel), 0, 3)
        gpu_grid.addWidget(self.gpu_args_edit, 0, 4)
        gpu_grid.addWidget(QLabel("帧数", gpu_panel), 0, 5)
        gpu_grid.addWidget(self.gpu_frames_spin, 0, 6)
        gpu_grid.addWidget(QLabel("超时", gpu_panel), 0, 7)
        gpu_grid.addWidget(self.gpu_timeout_spin, 0, 8)
        gpu_grid.addWidget(self.gpu_capture_button, 0, 9)
        gpu_grid.addWidget(self.gpu_cancel_button, 0, 10)
        gpu_grid.setColumnStretch(1, 2)
        gpu_grid.setColumnStretch(4, 1)
        root.addWidget(gpu_panel)

        self.gpu_detail = GpuCaptureDetail(self)
        self.gpu_detail.setObjectName("liveGpuDetail")
        self.gpu_detail.setHidden(True)
        root.addWidget(self.gpu_detail, 2)

        self.metric_grid = MetricGrid(self)
        root.addWidget(self.metric_grid, 3)

        log_title = QLabel("运行日志", self)
        root.addWidget(log_title)
        self.log_panel = LogPanel(self)
        root.addWidget(self.log_panel, 1)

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
        text = self.process_edit.text().strip()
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
        self.status_label.setText(str(text))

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
        self._syncing = True
        self.device_combo.blockSignals(True)
        try:
            self.device_combo.clear()
            for device_id, label in entries:
                self.device_combo.addItem(label, device_id)
            if entries:
                index = 0
                for position, (device_id, _label) in enumerate(entries):
                    if device_id == previous:
                        index = position
                        break
                self.device_combo.setCurrentIndex(index)
        finally:
            self.device_combo.blockSignals(False)
            self._syncing = False
        if not entries:
            self._clear_packages()
            self._set_status("未发现设备")
            self._log("未发现设备")
            return
        self._set_status("发现 {} 个设备".format(len(entries)))
        self._log("发现 {} 个设备".format(len(entries)))
        device = self.current_device()
        if device:
            self._load_packages(device)

    def _on_devices_error(self, message):
        self._set_status("获取设备失败")
        self._log("[错误] 获取设备失败: {}".format(message))

    def _on_device_changed(self, _index):
        if self._syncing or self._closed:
            return
        device = self.current_device()
        if device:
            self._load_packages(device)

    def _on_platform_changed(self, _text):
        if self._syncing or self._closed:
            return
        self._syncing = True
        try:
            self.device_combo.blockSignals(True)
            self.device_combo.clear()
            self.device_combo.blockSignals(False)
            self._clear_packages()
            self._packages_seq += 1
            self._packages_token = None
        finally:
            self._syncing = False
        self.refresh_devices()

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
        self.package_combo.blockSignals(True)
        try:
            self.package_combo.clear()
            self.package_combo.setEditText("")
        finally:
            self.package_combo.blockSignals(False)

    def _populate_packages(self, packages):
        items = [
            str(package).strip()
            for package in (packages or [])
            if str(package).strip()
        ]
        current = self.package_combo.currentText().strip()
        self.package_combo.blockSignals(True)
        try:
            self.package_combo.clear()
            self.package_combo.addItems(items)
            if current:
                index = self.package_combo.findText(current)
                if index >= 0:
                    self.package_combo.setCurrentIndex(index)
                else:
                    self.package_combo.setEditText(current)
            elif items:
                self.package_combo.setCurrentIndex(0)
            else:
                self.package_combo.setEditText("")
        finally:
            self.package_combo.blockSignals(False)

    def _on_packages_loaded(self, packages):
        self._populate_packages(packages)
        self._log("发现 {} 个应用".format(self.package_combo.count()))

    def _on_packages_error(self, message):
        self._clear_packages()
        self._set_status("获取应用列表失败")
        self._log("[错误] 获取应用列表失败: {}".format(message))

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
