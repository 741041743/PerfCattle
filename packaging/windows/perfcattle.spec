# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the portable Windows PerfCattle desktop build.

Produces a one-dir application (``PerfCattle.exe`` + ``_internal/``) that can
run on a clean Windows machine without Python, Flask, browser, RenderDoc,
Android SDK or Java. See ``packaging/windows/README.md``.
"""
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

SPEC_DIR = Path(SPECPATH).resolve()
REPO_ROOT = SPEC_DIR.parents[1]

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

APP_NAME = "PerfCattle"
CONTENTS_DIR = "_internal"
NATIVE_DEST = "native/gpu_engine"
NATIVE_BINARIES = (
    "perfcattle_gpu.dll",
    "perfcattle_gpu_hook.dll",
    "gpu_capture.exe",
    "gpu_replay.exe",
    "gpu_android.exe",
)

# ---------------------------------------------------------------- binaries
binaries = []
for name in NATIVE_BINARIES:
    source = REPO_ROOT / "native" / "build" / name
    if not source.is_file():
        raise SystemExit(
            "missing native binary: {} (build the native engine first: "
            "powershell -ExecutionPolicy Bypass -File packaging/windows/build.ps1)".format(
                source
            )
        )
    binaries.append((str(source), NATIVE_DEST))

# ------------------------------------------------------------------ datas
# Package data (assets/adb, assets/unity, assets/report_template,
# assets/scrcpy, core/config.json, templates, static). Code resolves these
# through the package directory, so they stay under perfcattle/.
datas = collect_data_files(
    "perfcattle",
    excludes=["**/__pycache__/**", "**/*.pyc", "**/*.pyo"],
)
# Extra copies matching the documented portable layout (_internal/assets/...).
for asset_name in ("adb", "unity"):
    asset_dir = REPO_ROOT / "perfcattle" / "assets" / asset_name
    if asset_dir.is_dir():
        datas.append((str(asset_dir), "assets/" + asset_name))

# Android native GPU capture layers (Vulkan + GLES/EGL). These are required by
# the desktop Android GPU capture flow; build_android.ps1 produces them.
ANDROID_LAYER_DEST = "assets/android/gpu"
ANDROID_LAYER_APKS = (
    "perfcattle-gpulayer.apk",
    "perfcattle-gleslayer.apk",
)
for name in ANDROID_LAYER_APKS:
    source = REPO_ROOT / "native" / "build" / "android" / name
    if not source.is_file():
        raise SystemExit(
            "missing Android GPU layer APK: {} (build it first: "
            "powershell -ExecutionPolicy Bypass -File "
            "native/gpu_engine/android/build_android.ps1)".format(source)
        )
    datas.append((str(source), ANDROID_LAYER_DEST))

# --------------------------------------------------------- hidden imports
def _include_module(name):
    if name == "perfcattle.__main__":
        # Legacy Flask web entry: not part of the desktop product.
        return False
    if name == "perfcattle.collector.ios_modern_worker":
        # Runs only inside the isolated iOS 17+ runtime, never in-process.
        return False
    if name.startswith("perfcattle.view") or name == "perfcattle.web":
        # Flask web UI is not used by the desktop application.
        return False
    return True


hiddenimports = collect_submodules("perfcattle", filter=_include_module)

# iOS 17+ modern capture runs perfcattle.collector.ios_modern_worker in an
# isolated pip-installed runtime (see perfcattle/service/ios_dependencies.py);
# it is never imported by the frozen app. Excluding it (and its optional heavy
# dependency tree) keeps the portable bundle lean while the legacy iOS worker
# and all desktop/Android/GPU/report paths remain fully bundled.
excludes = [
    "perfcattle.collector.ios_modern_worker",
    "pymobiledevice3",
    "ipsw_parser",
    "IPython",
    "jedi",
    "pandas",
    "sqlalchemy",
    "lxml",
    "fsspec",
    "pytest",
    "_pytest",
    "matplotlib",
    "paramiko",
    "nacl",
    "Crypto",
    "lz4",
    "lzss",
    "lzfse",
    "qh3",
    "invoke",
    "openpyxl",
    "pygments",
    "rich",
    "prompt_toolkit",
    "traitlets",
    "tkinter",
]

a = Analysis(
    [str(SPEC_DIR / "entry.py")],
    pathex=[str(REPO_ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    contents_directory=CONTENTS_DIR,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=APP_NAME,
)
