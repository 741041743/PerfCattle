<p align="center">
  <a>English</a> | <a href="./README.zh.md">中文</a> | <a href="./FAQ.md">FAQ</a> | <a href="https://mp.weixin.qq.com/s?__biz=MzkxMzYyNDM2NA==&mid=2247484506&idx=1&sn=b7eb6de68f84bed03001375d08e08ce9&chksm=c17b9819f60c110fd14e652c104237821b95a13da04618e98d2cf27afa798cb45e53cf50f5bd&token=1402046775&lang=zh_CN&poc_token=HKmRi2WjP7gf9CVwvLWQ2cRhrUR3wmbB9-fNZdD4" target="__blank">使用文档</a>
</p>

<p align="center">
<a href="#">
<img src="./perfcattle/static/logo/logo.svg" alt="PerfCattle 性能牛" width="120">
</a>
<br>
<b>PerfCattle · 性能牛</b>
</p>
<p align="center">
<a href="https://pypi.org/project/perfcattle/" target="__blank"><img src="https://img.shields.io/pypi/v/perfcattle" alt="perfcattle preview"></a>
<a href="https://pepy.tech/project/perfcattle" target="__blank"><img src="https://static.pepy.tech/personalized-badge/perfcattle?period=total&units=international_system&left_color=grey&right_color=orange&left_text=downloads"></a>

<br>
</p>

## 🔎Preview

PerfCattle (性能牛) is a real-time performance collection and analysis tool for **Android, iOS, and Windows desktop**. On Windows it runs as a **native PySide6 desktop application** with a built-in **native GPU frame-capture engine** (Windows D3D11/D3D12 plus Android Vulkan/GLES/EGL layered capture) — no browser, no Flask server, and no RenderDoc dependency are required. The original Flask/web UI remains available as a legacy compatibility entry point.

Unlike traditional tools that focus mainly on system-level CPU, memory and FPS metrics, PerfCattle goes deeper into the Unity runtime: it parses Profiler / MemoryProfiler data directly and supports one-click FrameDebugger capture of the current frame, recording frame and thread timings, hotspots, Draw Calls, render events, Shader/Pass information, meshes and render state.

It helps developers quickly pinpoint deep CPU, GPU and rendering-pipeline bottlenecks, and make data-driven decisions to improve application performance and quality.

![PerfCattle](perfcattle/static/image/readme/home.png)

## 📦Requirements

- Install Python 3.10+ [**Download**](https://www.python.org/downloads/)
- Windows desktop app: install PySide6 (`pip install PySide6-Essentials`), or use the portable PyInstaller build (see [packaging/windows/README.md](packaging/windows/README.md))
- Install adb and configure environment variables for Android/iOS device capture (PerfCattle's bundled adb may not fit your computer) [**Download**](https://developer.android.com/studio/releases/platform-tools)

💡 If Windows users need to test ios, install and start Itunes. [**Documentation**](https://github.com/alibaba/taobao-iphone-device)  (Not support iOS17)

## 📥Installation

### default

```shell
pip install -U perfcattle    (pip install perfcattle==version)
```

### mirrors

```shell
pip install -i  https://mirrors.ustc.edu.cn/pypi/web/simple -U perfcattle
```

💡 If your network is unable to download through [pip install -U perfcattle], please try using mirrors to download, but the download of PerfCattle may not be the latest version.

## 🚀Quickstart

### Windows desktop app (recommended)

```shell
pip install -e .
python -m perfcattle.desktop
```

The desktop app prepares writable runtime folders (`PERFCATTLE_HOME`,
`%LOCALAPPDATA%\PerfCattle` when packaged), writes runtime logs under
`<data home>/logs/perfcattle.log`, and provides live APM capture, reports,
analysis, compare, settings, Unity FrameDebugger, and **GPU frame capture**.
Portable no-Python packaging is documented in
[packaging/windows/README.md](packaging/windows/README.md); native hook
scope/limitations and the native build (CMake/Ninja/GoogleTest) are documented
in [native/README.md](native/README.md). Headless smoke test:

```shell
python -m perfcattle.desktop --self-test
```

### GPU frame capture (native engine)

- **Windows D3D11 / D3D12:** launch a local target executable from the desktop
  GPU capture action; `perfcattle_gpu_hook.dll` observes `D3D11CreateDevice*`,
  DXGI factory swapchain creation, draw/clear/dispatch calls and `Present`
  (D3D12: `D3D12CreateDevice` / DXGI factory / command lists/queues), then
  stores `report/<scene>/gpu/<capture>/capture.pccap` + `capture.json` +
  `replay.json`. Capture is **observation-only** (format v1 records events and
  resources; no command replay or pixel readback is fabricated).
- **Android Vulkan and GLES/EGL:** in the desktop live page select the Android
  device and package as usual, then choose **GPU 抓帧 → 当前 Android 应用**.
  Graphics API defaults to **Auto Detect** (inspects the running debuggable
  app's memory maps for GLES/EGL vs Vulkan); `Vulkan` / `GLES / EGL` can also be
  chosen manually. Because Android only loads GPU debug layers when a process
  starts, click **重启应用并准备抓帧** (Restart App & Arm Capture), wait for the
  restarted game to enter the target scene, then click **抓取当前帧** (Capture
  Current Frame) to capture that frame. The app resolves the launchable Activity
  automatically, deploys the bundled native layer APK over adb with the
  `--force-queryable` visibility override, captures one frame and restores all
  GPU debug settings/properties and device files afterwards. The capture is
  archived into the active report, the latest report, or a standalone report
  exactly like the Windows flow; the same backend is also available via
  `PerfCattleService.gpu_capture_android_frame()` and the `gpu_android.exe` CLI.
- GPU captures are listed in the report detail view, included in report ZIP and
  compare exports (`gpu/**`), and validated as incomplete if the binary/sidecar
  pair is truncated, missing or inconsistent. D3D11 and Android GLES captures
  also store an optional backbuffer **thumbnail** (`thumbnail.rgba` in the
  capture directory, converted to `thumbnail.png` when archived, max width
  480 px) shown next to the GPU capture details; D3D12 and Vulkan captures
  currently omit thumbnails.

### Legacy web/Flask compatibility entry (desktop is the user-facing UI)

```shell
python -m perfcattle
python -m perfcattle --host=ip --port=port
```

The Flask UI/API routes remain for compatibility and existing automation/tests;
they are not started by the desktop application.

### Log file

The desktop app and legacy web entry write runtime logs to
`<data home>/logs/perfcattle.log` (packaged/data-home mode) or
`logs/perfcattle.log` in the current directory by default. The console only
shows errors.

```shell
python -m perfcattle --log_file=/path/to/perfcattle.log
```

## 🏴󠁣󠁩󠁣󠁭󠁿Python API

```python
# perfcattle version : >= 2.8.5
from perfcattle.service.monitor import AppPerformanceMonitor
from perfcattle.device.manager import Devices

d = Devices()
processList = d.getPid(deviceId='ca6bd5a5', pkgName='com.bilibili.app.in') # for android
print(processList) # ['{pid}:{packagename}',...]

apm = AppPerformanceMonitor(pkgName='com.bilibili.app.in',platform='Android', deviceId='ca6bd5a5', surfaceview=True, 
                            noLog=False, pid=None, record=False, collect_all=False, duration=0)
# apm = AppPerformanceMonitor(pkgName='com.bilibili.app.in', platform='iOS') only supports one device
# surfaceview： False = gfxinfo (Developer - GPU rendering mode - adb shell dumpsys gfxinfo)
# noLog : False (Save test data to log file)

# ************* Collect a performance parameter ************* #
cpu = apm.collectCpu() # %
memory = apm.collectMemory() # MB
memory_detail = apm.collectMemoryDetail() # MB
network = apm.collectNetwork(wifi=True) # KB
fps = apm.collectFps() # HZ
battery = apm.collectBattery() # level:% temperature:°C current:mA voltage:mV power:w
gpu = apm.collectGpu() # %
disk = apm.collectDisk()
thermal = apm.collectThermal()
# ************* Collect all performance parameter ************* #
 
if __name__ == '__main__':
  apm = AppPerformanceMonitor(pkgName='com.bilibili.app.in',platform='Android', deviceId='ca6bd5a5', surfaceview=True, 
                              noLog=False, pid=None, record=False, collect_all=True, duration=0)
  # apm = AppPerformanceMonitor(pkgName='com.bilibili.app.in', platform='iOS',  deviceId='xxxx', noLog=False, record=False, collect_all=True, duration=0)
  #duration: running time (second)
  #record: record android screen
  apm.collectAll(report_path=None) # report_path='/test/report.html'

# in other python file
from perfcattle.service.monitor import AppPerformanceMonitor

AppPerformanceMonitor.stop() # stop perfcattle
```

## 🏴󠁣󠁩󠁣󠁭󠁿Service API

### Start the service in the background

```
# perfcattle version >= 2.1.5

macOS/Linux: nohup python3 -m perfcattle &
Windows: start /min python3 -m perfcattle &
```

### Request performance data from api

```shell
Android: http://{ip}:{port}/apm/collect?platform=Android&deviceid=ca6bd5a5&pkgname=com.bilibili.app.in&target=cpu
iOS: http://{ip}:{port}/apm/collect?platform=iOS&pkgname=com.bilibili.app.in&target=cpu

target in ['cpu','memory','memory_detail','network','fps','battery','gpu']
```

## 🔥Features

* **No ROOT/Jailbreak:** No need of Root for Android devices, Jailbreak for iOS devices. Efficiently solving the test and analysis challenges in Android & iOS performance.
* **Data Integrality:** We provide the data about CPU, GPU, Memory, Battery, Network,FPS, Jank, etc., which you may easy to get.
* **Beautiful Report:** A beautiful and detailed report analysis, where to store, visualize, edit, manage, and download all the test cases collected with PerfCattle no matter where you are or when is it.
* **Useful Monitoring Settings:** Support setting alarm values, collecting duration, and accessing mobile devices on other PC machines during the monitoring process.
* **PK Model:** Supports simultaneous comparative testing of two mobile devices.

  - 🌱2-devices: test the same app on two different phones.
  - 🌱2-apps: test two different apps on two phones with the same configuration.
* **Multi-Report Compare:** Select 2–6 normal reports of the same app and platform on the report page. The summary table expands per scene, and multi-metric charts are split into separate charts with one series per scene.
* **Collect In Python/API:** Support Python and API to collect performance data, helping users easily integrate into automated testing processes.
* **GPU Extended Stats:** Optional GPU clock, bus vote, temperature, memory and Adreno read/write bandwidth. The report shows bandwidth as **MB/frame**, aligned with the FPS samples.
* **Unity Capture:** Record Unity Profiler / MemoryProfiler data alongside the normal APM session. It prefers the Editor's PlayerConnection protocol (Unity 2022.3 verified, no game changes) and falls back to a drop-in Unity helper when the protocol is unavailable. Unity 2022.3 v16 snapshots are converted to `.snap` locally without Helper scripts or the Editor; PerfCattle parses `.snap` itself into `memory_*.snap.json` (Memory Labels, allocation areas/roots, callstacks, native object types and system memory) without Unity. Raw files are archived under `report/<scene>/unity/`; exporting a test report bundles them with the performance data and an offline JSON.
* **Unity Profiler JSON Export:** Report export converts `profiler.raw` into JSON (frame/thread timings, hotspot markers, GC allocations, slowest-frame call trees) so captures can be analysed without Unity.
* **Unity FrameDebugger Capture:** Capture the connected Unity Player's current frame with one click through the PlayerConnection protocol (choose 1–10 frames per capture) — no Unity Editor or Wireshark required. Collects the render event list and per-event details (shader/pass, mesh, vertex/index counts, render target, blend/depth/raster state, shader properties, keywords and textures), aligns live frame hashes, strips heavy preview pixels, and writes `frame_debugger_*.frame-debugger.raw` / `.json` into the scene's `unity/` archive so reports can be exported and analysed offline by AI. With the helper script in the build, captures automatically pause the game, step one frame between frames and resume, so consecutive frames during scrolling still get full details.
* **Native Frame Capture Enhancement (inside PerfCattle, zero external dependencies):** Built directly on Unity PlayerConnection FrameDebugger, with no Unity Editor, RenderDoc, extra connection or environment setup: parses and saves a **frame render-target screenshot PNG** and **per-event render-target thumbnails**, computes **mesh vertex bounds/submeshes**, exposes **shader properties/keywords/texture bindings** and per-event blend/depth/stencil/raster state, groups **render passes** from render target/clear changes, and summarizes Shader/render-target/texture/mesh resources. The report detail view shows the frame screenshot, event thumbnails, pass filtering and expandable pipeline state. Analysis is stored in the `analysis` field of `frame_debugger_*.frame-debugger.json`; PNG assets ship in the report ZIP and are embedded in offline HTML exports. Every value comes from the game's own debug protocol; GPU byte sizes and timings are never fabricated.
* **Comparison Export:** The compare page exports a ZIP with `compare.xls` / `compare.json` plus every report's original Excel, metadata, Unity Profiler JSON and `.raw` / `.snap` / `.snapshot` binaries plus frame screenshots/thumbnails.
* **Native GPU Frame Capture (D3D11/D3D12 + Android Vulkan/GLES):** The Windows desktop app captures local Direct3D targets through an injected observation-only hook DLL (D3D11, including swapchains created through DXGI factories after `D3D11CreateDevice`; D3D12), and captures the currently selected Android app through bundled Vulkan/GLES debug layers driven over adb (reusing the live page device/package/Activity, with API and trigger-delay options). Captures record events/resources/metadata into a versioned capture format (`report/<scene>/gpu/`). D3D11 and Android GLES captures also store an optional backbuffer thumbnail (`thumbnail.rgba` → `thumbnail.png` on archive) shown in the capture detail and exported with the report. Android layers snapshot/restore device state. Report ZIP and compare exports include `gpu/**`; truncated, missing or mismatched captures are rejected as incomplete. See [native/README.md](native/README.md).
* **Comparison HTML Export:** The compare page's "Export HTML" writes a self-contained `compare_<app>_<time>.html` with the summary tables and every chart's data embedded, so the comparison can be opened and read offline in a browser without running PerfCattle. Fields match the compare page and the export bundle.
* **Auditable Exports:** Report ZIPs also include every raw `.log`, `apm_session.json` and a `manifest.json` (per-file size and sample count), so the aggregate Excel/JSON can be re-checked offline. Collectors mark each sample with an explicit status (`ok` / `cached` / `missing` / `permission_denied` / ...) instead of faking failures as zeros, and a truncated Unity `profiler.raw` is flagged in `meta.json` (`raw_complete=false`).
* **Deep Profiler / Profiler Modules:** Tick the same Profiler Modules as the Unity Profiler and toggle Deep Profiler; in protocol mode both can be changed live during a capture (Deep Profiler requires the build's Deep Profiling Support).
* **Unity Game Panel:** Protocol mode parses the raw Profiler stream directly (Unity 2022.2+), with the in-game helper as an option. It shows CPU/GPU frame time, Draw Calls, SetPass Calls, Batches, Triangles, Vertices, GC Alloc, used memory, plus Render Textures, Used Buffers and vertex/index buffer uploads (count + memory), and writes them to the report and comparison pages on the same time axis as system CPU.
* **Unity Hotspots:** Per-frame Timeline (thread rows of marker blocks), Hierarchy (merged call paths with Total/Self/Calls/GC) and Raw Hierarchy (unmerged calls), with thread selection and sorting in the analysis page.
* **Unity Capture Guide:** [docs/UNITY_CAPTURE.md](docs/UNITY_CAPTURE.md) — supported PlayerConnection versions, wire format, Area→Category mapping, and the checklist for adding a new Unity version or Profiler feature.

## Develop

* https://github.com/pallets/flask
* https://github.com/tabler/tabler

## Browser

<img src="https://cdn.nlark.com/yuque/0/2023/png/153412/1677553244198-96ce5709-f33f-4038-888f-f330d1f74450.png" alt="Chrome" width="50px" height="50px" />

## Terminal

- windows: PowerShell
- macOS：iTerm2 (https://iterm2.com/)

## 💕Thanks

- https://github.com/smart-test-ti/SoloX

## 💬Contact

Scan the WeChat QR code to contact the author.

<img src="./perfcattle/static/image/communicate.png" alt="WeChat Contact" width="300">
