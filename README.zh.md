<p align="center">
  <a>中文</a> | <a href="./README.md">English</a> | <a href="./FAQ.md">FAQ</a> | <a href="https://mp.weixin.qq.com/s?__biz=MzkxMzYyNDM2NA==&mid=2247484506&idx=1&sn=b7eb6de68f84bed03001375d08e08ce9&chksm=c17b9819f60c110fd14e652c104237821b95a13da04618e98d2cf27afa798cb45e53cf50f5bd&token=1402046775&lang=zh_CN&poc_token=HKmRi2WjP7gf9CVwvLWQ2cRhrUR3wmbB9-fNZdD4" target="__blank">使用文档</a>
</p>

<p align="center">
<a href="#">
<img src="./perfcattle/static/logo/logo.svg" alt="性能牛 PerfCattle" width="120">
</a>
<br>
<b>性能牛 · PerfCattle</b>
</p>
<p align="center">
<a href="https://pypi.org/project/perfcattle/" target="__blank"><img src="https://img.shields.io/pypi/v/perfcattle" alt="perfcattle preview"></a>
<a href="https://pepy.tech/project/perfcattle" target="__blank"><img src="https://static.pepy.tech/personalized-badge/perfcattle?period=total&units=international_system&left_color=grey&right_color=orange&left_text=downloads"></a>
<br>
</p>

## 🔎简介

性能牛（PerfCattle）是一款面向 **Android、iOS 与 Windows 桌面** 的实时性能采集与分析工具。Windows 上提供 **PySide6 原生桌面应用** 与内置 **原生 GPU 抓帧引擎**（Windows D3D11/D3D12 以及 Android Vulkan/GLES/EGL 分层抓帧），无需浏览器、Flask 服务或 RenderDoc 依赖。原有 Flask/Web 界面继续作为兼容的旧入口保留。

区别于传统性能工具主要停留在系统层面的 CPU、内存、FPS 等指标，性能牛还能深入 Unity 运行时：直接解析 Profiler / MemoryProfiler 数据，并支持一键捕获 FrameDebugger 当前帧，记录帧耗时、线程耗时、热点函数、Draw Call、渲染事件、Shader/Pass、网格与渲染状态等完整信息。

帮助开发者快速定位 CPU、GPU 及渲染管线中的深层性能瓶颈，用数据驱动优化决策，持续提升应用的性能与品质。

![PerfCattle](perfcattle/static/image/readme/home.png)

## 📦环境

- 安装 Python 3.10+ [**Download**](https://www.python.org/downloads/)
- Windows 桌面应用：安装 PySide6（`pip install PySide6-Essentials`），或使用便携打包版本（见 [packaging/windows/README.md](packaging/windows/README.md)）
- Android/iOS 设备采集需要安装 adb 并配置环境变量（PerfCattle 自带 adb 不一定适配你的电脑）[**Download**](https://developer.android.com/studio/releases/platform-tools)

💡 如果Windows用户需要测试iOS，请先安装Itunes. [**参考**](https://github.com/alibaba/taobao-iphone-device)  （不支持iOS17）

## 📥安装

### 默认

```shell
pip install -U perfcattle (指定版本：pip install perfcattle==版本)
```

### 镜像

```shell
pip install -i  https://mirrors.ustc.edu.cn/pypi/web/simple -U perfcattle
```

💡 如果你的网络无法通过 [pip install -U perfcattle] 下载, 可以尝试使用镜像下载，但是可能不是最新版本.

## 🚀启动

### Windows 桌面应用（推荐）

```shell
pip install -e .
python -m perfcattle.desktop
```

桌面应用会准备可写运行目录（`PERFCATTLE_HOME`，打包后默认
`%LOCALAPPDATA%\PerfCattle`），运行日志写入
`<data home>/logs/perfcattle.log`，提供实时 APM 采集、报告、分析、对比、设置、
Unity FrameDebugger 与 **GPU 抓帧**。免 Python 便携打包见
[packaging/windows/README.md](packaging/windows/README.md)；原生 hook 范围/限制与
原生构建（CMake/Ninja/GoogleTest）见 [native/README.md](native/README.md)。
无界面冒烟自检：

```shell
python -m perfcattle.desktop --self-test
```

### GPU 抓帧（原生引擎）

- **Windows D3D11 / D3D12：** 从桌面 GPU 抓帧入口启动本地目标可执行文件，
  `perfcattle_gpu_hook.dll` 以只观察方式拦截 `D3D11CreateDevice*`、DXGI 工厂
  创建 swapchain、Draw/Clear/Dispatch 与 `Present`（D3D12 为
  `D3D12CreateDevice` / DXGI 工厂 / command list/queue），产物写入
  `report/<scene>/gpu/<capture>/capture.pccap`、`capture.json`、`replay.json`。
  抓帧格式 v1 只记录事件/资源元数据，不伪造命令回放或像素回读。
- **Android Vulkan / GLES/EGL：** `perfcattle.gpu.android_controller` 通过 adb
  部署原生 layer APK 抓取一帧，并在所有退出路径恢复 GPU 调试设置/属性和设备文件。
- GPU 抓帧会显示在报告详情中，并包含在报告 ZIP 与对比导出（`gpu/**`）里；
  二进制/sidecar 截断、缺失或不一致时判定为不完整/无效。D3D11 与 Android GLES
  抓帧还会保存可选的 backbuffer **缩略图**（抓帧目录中的 `thumbnail.rgba`，归档时
  转为 `thumbnail.png`，最大宽度 480 px），在 GPU 抓帧详情中显示；D3D12 与
  Vulkan 抓帧暂不生成缩略图。

### 旧版 Web/Flask 兼容入口（桌面应用为默认界面）

```shell
python -m perfcattle
python -m perfcattle --host={ip} --port={port}
```

Flask 页面/API 继续保留用于兼容与既有自动化/测试，桌面应用不会启动 Flask。

### 日志文件

桌面应用与旧版 Web 入口默认将运行日志写入
`<data home>/logs/perfcattle.log`（打包/数据目录模式）或当前目录的
`logs/perfcattle.log`，控制台只输出错误日志。

```shell
python -m perfcattle --log_file=/path/to/perfcattle.log
```

## 🏴󠁣󠁩󠁣󠁭󠁿使用python收集

```python
# perfcattle version : >= 2.9.0
from perfcattle.service.monitor import AppPerformanceMonitor
from perfcattle.device.manager import Devices

d = Devices()
processList = d.getPid(deviceId='ca6bd5a5', pkgName='com.bilibili.app.in') # for android
print(processList) # ['{pid}:{packagename}',...]，一个app可能会有多个进程，如果需要指定pid，可以从这里获取

apm = AppPerformanceMonitor(pkgName='com.bilibili.app.in',platform='Android', deviceId='ca6bd5a5', surfaceview=True, 
                            noLog=False, pid=None, record=False, collect_all=False)
# apm = AppPerformanceMonitor(pkgName='com.bilibili.app.in', platform='iOS')
# surfaceview： 为False时是使用gfxinfo方式，需要在手机上设置：(手机开发者 - GPU渲染模式 - adb shell dumpsys gfxinfo) 不推荐使用这种方式
# noLog : False (保存测试数据到log文件中)

# ************* 收集单个性能参数 ************* #
cpu = apm.collectCpu() # %
memory = apm.collectMemory() # MB
memory_detail = apm.collectMemoryDetail() # MB
network = apm.collectNetwork(wifi=True) # KB，wifi=False 时读取移动数据接口流量
fps = apm.collectFps() # HZ
battery = apm.collectBattery() # level:% temperature:°C current:mA voltage:mV power:w
gpu = apm.collectGpu() # % 安卓只支持高通芯片的手机
disk = apm.collectDisk() # KB
thermal = apm.collectThermal() #温度传感器，收集各个部件的温度（一些手机可能没有权限）

# ************* 收集所有性能参数 ************* #
 
if __name__ == '__main__':  #必须要在__name__ == '__main__'里面执行
  apm = AppPerformanceMonitor(pkgName='com.bilibili.app.in',platform='Android', deviceId='ca6bd5a5', surfaceview=True, 
                              noLog=False, pid=None, record=False, collect_all=True, duration=0)
  # apm = AppPerformanceMonitor(pkgName='com.bilibili.app.in', platform='iOS',  deviceId='xxxx', noLog=False, record=False, collect_all=True, duration=0)
  #duration: 执行时长（秒），只有>0的时候才生效，=0时会持续执行
  #record: 是否录制
  apm.collectAll(report_path=None) # report_path='/test/report.html', None则保存在默认路径

# 在另外的python脚本中可以主动终止perfcattle服务，无需等待设置的执行时长结束
from perfcattle.service.monitor import AppPerformanceMonitor

AppPerformanceMonitor.stop()
```

## 🏴󠁣󠁩󠁣󠁭󠁿使用API收集

### 后台启动服务

```
# perfcattle version >= 2.8.7

macOS/Linux: nohup python3 -m perfcattle &
Windows: start /min python3 -m perfcattle &
```

### 通过api请求数据

```shell
Android: http://{ip}:{port}/apm/collect?platform=Android&deviceid=ca6bd5a5&pkgname=com.bilibili.app.in&target=cpu
iOS: http://{ip}:{port}/apm/collect?platform=iOS&pkgname=com.bilibili.app.in&target=cpu

target in ['cpu','memory','memory_detail','network','fps','battery','gpu']
```

## 🔥功能

* **无需ROOT/越狱:** Android设备无需ROOT，iOS设备无需越狱。高效解决Android & iOS性能测试分析难题。
* **数据完整性:** 可提供FPS、Jank、CPU、GPU、Memory、Battery 、Network、Disk等性能参数，这些您都可以轻松获得。
* **美观的报告看板:** 报告看板，您可以随时随地存储、可视化、编辑、管理和下载使用任何版本的PerfCattle收集的所有测试数据。
* **好用的监控设置:** 支持在监控过程中设置告警值、收集时长、访问其他PC机器的移动设备。
* **比对模式:** 支持两台移动设备同时对比测试。

  - 🌱2-devices: 使用两台不同的设备测试同一个app。
  - 🌱2-apps: 使用两台配置相同的设备测试两个不同的app。
* **多报告对比:** 在测试报告页勾选 2–6 份同 App、同平台的正常报告即可进入对比页；摘要表按场景展开，多指标图表拆成独立曲线表，每个场景一条曲线。对比页与对比导出覆盖 Unity/GPU 的全部已采集计数器（批处理、渲染线程、GC、Unity/GC/Native 内存、GPU 频率/温度/显存/带宽等），指标清单集中在 `perfcattle/report/metric_catalog.py`，新增采集项只登记一次。
* **API收集性能数据:** 支持python、API收集性能数据，帮助用户轻松集成在CI/CD流程。
* **Unity 采集:** 在 APM 会话中同时录制 Unity Profiler / MemoryProfiler 原始数据；优先使用 PlayerConnection 协议（已验证 Unity 2022.3，无需改游戏），协议不可用时自动回退到工程内脚本。Unity 2022.3 v16 协议快照由性能牛直接转为 `.snap`，无需接入 Helper 或安装 Editor。测试报告分为性能录制、内存数据、渲染抓帧三页，支持独立离线 HTML 导出；PerfCattle 可自行解析 `.snap` 生成 `memory_*.snap.json`（Memory Labels、分配区域/根引用、调用栈、原生对象类型与系统内存摘要），不依赖 Unity。原始文件归档在 `report/<scene>/unity/`，测试报告页导出时会与性能数据、离线 JSON 一起打包。
* **Unity Profiler 离线 JSON:** 导出报告时自动把 `profiler.raw` 转成 JSON（帧耗时、线程耗时、热点 marker、GC 分配、最慢帧调用树），无 Unity 环境也能分析。
* **Unity FrameDebugger 一键捕获:** 直接通过 PlayerConnection 协议捕获当前 Unity 设备帧（可选一次抓取 1–10 帧），无需 Unity Editor 或 Wireshark。采集事件列表和逐事件详情（Shader/Pass、Mesh、顶点/索引数、渲染目标、混合/深度/光栅状态、Shader 属性、关键字和纹理），自动对齐实时跳变的 frame hash、剥离大体积预览像素，并将 `frame_debugger_*.frame-debugger.raw` / `.json` 写入场景报告的 `unity/` 目录，随报告 ZIP 导出供离线分析和 AI 使用。工程内放入 Helper 脚本后，抓帧会自动 `pause` 游戏、多帧之间 `step 1` 逐帧推进再 `resume`，因此滑动过程中的连续帧也能抓到完整详情。
* **原生帧抓取增强（性能牛内部实现，无外部依赖）:** 直接基于 Unity PlayerConnection FrameDebugger 在性能牛内完成深度帧分析，无需 Unity Editor、RenderDoc 或额外连接/环境：解析并保存 **当前帧渲染目标截图 PNG** 与 **逐事件渲染目标缩略图**，计算 **Mesh 顶点包围盒/子网格**，展开 **Shader 属性/关键字/纹理绑定** 与逐事件混合/深度/模板/光栅状态；按渲染目标/清屏变化划分 **渲染 Pass 分组**，汇总 Shader/渲染目标/纹理/网格资源；报告详情支持帧截图、逐事件缩略图、Pass 筛选和管线状态展开。分析写入 `frame_debugger_*.frame-debugger.json` 的 `analysis` 字段，PNG 资产随报告 ZIP 与离线 HTML 一起导出，全部数据来自游戏自身调试协议，不虚构 GPU 字节数或耗时。
* **对比报告导出:** 对比页可导出 ZIP，内含 `compare.xls` / `compare.json` 对比汇总，以及每份报告的原始 Excel、元信息、Unity Profiler 离线 JSON、`.raw` / `.snap` / `.snapshot` 二进制文件与帧截图/缩略图 PNG。
* **原生 GPU 抓帧（D3D11/D3D12 + Android Vulkan/GLES）:** Windows 桌面应用通过注入的只观察 hook DLL 抓取本地 Direct3D 目标（D3D11 覆盖 `D3D11CreateDevice` 后经 DXGI 工厂创建 swapchain 的路径；D3D12 覆盖 `D3D12CreateDevice` 等），以版本化抓帧格式保存到 `report/<scene>/gpu/`；D3D11 与 Android GLES 还会保存可选的 backbuffer 缩略图（`thumbnail.rgba` → 归档时转为 `thumbnail.png`），在抓帧详情中预览并随报告导出。Android Vulkan 与 GLES/EGL 通过 adb 部署 layer 并完整快照/恢复设备状态。报告 ZIP 与对比导出包含 `gpu/**`；截断、缺失或不匹配的抓帧会被判定为不完整。详见 [native/README.md](native/README.md)。
* **对比报告 HTML 导出:** 对比页的「导出 HTML」生成一份自包含的 `compare_<app>_<time>.html`，摘要表与全部曲线数据内嵌在文件里，用浏览器直接打开即可离线查看，不需要运行 PerfCattle；字段与对比页/导出包一致。
* **Deep Profiler / Profiler Modules:** 像 Unity Profiler 一样勾选要采集的 Module，并支持 Deep Profiler 开关；协议模式下可在采集中热切换（Deep Profiler 需构建时开启 Deep Profiling Support）。
* **Unity 游戏面板:** Protocol 模式直接解析原始 Profiler 流（Unity 2022.2+），也可选用工程内脚本；显示 CPU/GPU 帧耗时、Draw Calls、SetPass Calls、Batches、三角面、顶点数、GC Alloc、已用内存，以及 Render Textures、Used Buffers、顶点/索引缓冲上传（数量 + 内存），并与系统 CPU 按同一时间轴写入报告和对比分析。
* **Unity 热点函数:** 在报告分析页按帧查看 Timeline（按线程的采样色块）、Hierarchy（合并调用路径的 Total/Self/Calls/GC）和 Raw Hierarchy（不合并），支持线程选择与排序。
* **Unity 采集技术文档:** [docs/UNITY_CAPTURE.md](docs/UNITY_CAPTURE.md) — 已支持的 PlayerConnection 版本、线协议格式、Area→Category 映射，以及新增 Unity 版本 / Profiler 功能的扩展清单。

## 浏览器

<img src="https://cdn.nlark.com/yuque/0/2023/png/153412/1677553244198-96ce5709-f33f-4038-888f-f330d1f74450.png" alt="Chrome" width="50px" height="50px" />

## 终端

- windows: PowerShell
- macOS：iTerm2 (https://iterm2.com/)

## 💕感谢

- https://github.com/smart-test-ti/SoloX

## 联系

微信扫码联系作者

<img src="./perfcattle/static/image/communicate.png" alt="微信联系" width="300">
