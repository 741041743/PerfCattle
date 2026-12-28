# -*- encoding: utf-8 -*-
"""Task 11 packaging contract tests: runtime dirs, bridge layout, spec, smoke."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from perfcattle.core import runtime_paths
from perfcattle.core.runtime_paths import RuntimePathError, ensure_writable
from perfcattle.gpu import bridge as bridge_module
from perfcattle.gpu.bridge import GpuBridgeError, NativeGpuBridge

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGING_DIR = REPO_ROOT / "packaging" / "windows"
SPEC_PATH = PACKAGING_DIR / "perfcattle.spec"
BUILD_SCRIPT = PACKAGING_DIR / "build.ps1"
README_PATH = PACKAGING_DIR / "README.md"
ENTRY_PATH = PACKAGING_DIR / "entry.py"
DIST_APP_DIR = REPO_ROOT / "dist" / "PerfCattle"
DIST_EXE = DIST_APP_DIR / "PerfCattle.exe"
NATIVE_BUILD = REPO_ROOT / "native" / "build"
NATIVE_BINARIES = (
    "perfcattle_gpu.dll",
    "perfcattle_gpu_hook.dll",
    "gpu_capture.exe",
    "gpu_replay.exe",
    "gpu_android.exe",
)


REQUIRE_GPU_PROBE = os.environ.get("PERFCATTLE_REQUIRE_GPU_PROBE", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}


def _assert_self_test_gpu_probe(payload):
    """A legitimate unavailable probe still succeeds; opt in to require True."""
    probe = payload["gpu_probe"]
    assert isinstance(probe, dict)
    available = probe.get("available")
    assert isinstance(available, bool)
    if REQUIRE_GPU_PROBE:
        assert available is True, probe


@pytest.fixture
def isolated_perfcattle_env(monkeypatch):
    """Remove PERFCATTLE_* env vars and restore env + cache class state."""
    from perfcattle.core.selection_cache import ApmSelectionCache
    from perfcattle.core.settings_cache import ApmSettingsCache

    cache_classes = (ApmSelectionCache, ApmSettingsCache)
    saved_caches = [
        (cls, cls.CONFIG_DIR, cls.CACHE_PATH) for cls in cache_classes
    ]
    saved = {
        key: value
        for key, value in os.environ.items()
        if key.startswith("PERFCATTLE_")
    }
    for key in list(os.environ):
        if key.startswith("PERFCATTLE_"):
            monkeypatch.delenv(key, raising=False)
    try:
        yield monkeypatch
    finally:
        for key in list(os.environ):
            if key.startswith("PERFCATTLE_") and key not in saved:
                os.environ.pop(key, None)
        for key, value in saved.items():
            os.environ[key] = value
        for cls, config_dir, cache_path in saved_caches:
            cls.CONFIG_DIR = config_dir
            cls.CACHE_PATH = cache_path


def _not_frozen(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)


def _frozen(monkeypatch, meipass: Path, exe: Path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))


# ------------------------------------------------------------ runtime paths


def test_dev_runtime_paths_keep_legacy_cwd_and_home_defaults(
    monkeypatch, tmp_path, isolated_perfcattle_env
):
    _not_frozen(monkeypatch)
    monkeypatch.chdir(tmp_path)
    fake_home = tmp_path / "home"
    monkeypatch.setattr(runtime_paths, "_home_dir", lambda: fake_home)

    assert runtime_paths.is_frozen() is False
    assert runtime_paths.uses_data_home() is False
    assert runtime_paths.data_dir() == tmp_path
    assert runtime_paths.report_dir() == tmp_path / "report"
    assert runtime_paths.config_dir() == fake_home / ".perfcattle"

    prepared = runtime_paths.prepare_runtime()
    assert prepared["active"] is False
    assert prepared["report_dir"] == str(tmp_path / "report")
    assert prepared["config_dir"] == str(fake_home / ".perfcattle")
    assert not (tmp_path / "report").exists()
    assert not (fake_home / ".perfcattle").exists()
    assert "PERFCATTLE_HOME" not in os.environ


def test_frozen_runtime_paths_use_localappdata_and_prepare_dirs(
    monkeypatch, tmp_path, isolated_perfcattle_env
):
    _not_frozen(monkeypatch)
    meipass = tmp_path / "app" / "_internal"
    meipass.mkdir(parents=True)
    exe = tmp_path / "app" / "PerfCattle.exe"
    _frozen(monkeypatch, meipass, exe)
    local = tmp_path / "localappdata"
    local.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(local))

    expected_home = local / "PerfCattle"
    assert runtime_paths.is_frozen() is True
    assert runtime_paths.data_dir() == expected_home
    assert runtime_paths.report_dir() == expected_home / "report"
    assert runtime_paths.config_dir() == expected_home / "config"
    assert not expected_home.exists()

    prepared = runtime_paths.prepare_runtime()
    assert prepared["active"] is True
    assert prepared["frozen"] is True
    assert expected_home.is_dir()
    assert (expected_home / "report").is_dir()
    assert (expected_home / "config").is_dir()
    assert os.environ["PERFCATTLE_HOME"] == str(expected_home)
    assert os.environ["PERFCATTLE_REPORT_DIR"] == str(expected_home / "report")
    assert os.environ["PERFCATTLE_CONFIG_DIR"] == str(expected_home / "config")


def test_frozen_runtime_paths_fall_back_to_home_when_localappdata_unusable(
    monkeypatch, tmp_path, isolated_perfcattle_env
):
    _not_frozen(monkeypatch)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "app" / "_internal"), raising=False)
    fake_home = tmp_path / "home"
    monkeypatch.setattr(runtime_paths, "_home_dir", lambda: fake_home)

    # LOCALAPPDATA points at a regular file -> cannot contain PerfCattle dir.
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(blocker))
    assert runtime_paths.data_dir() == fake_home / "PerfCattle"

    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert runtime_paths.data_dir() == fake_home / "PerfCattle"


def test_frozen_runtime_paths_fall_back_when_localappdata_write_probe_fails(
    monkeypatch, tmp_path, isolated_perfcattle_env
):
    _not_frozen(monkeypatch)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "app" / "_internal"), raising=False)
    fake_home = tmp_path / "home"
    monkeypatch.setattr(runtime_paths, "_home_dir", lambda: fake_home)
    local = tmp_path / "localappdata"
    local.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    # On Windows os.access reports writable even when ACLs reject writes.
    monkeypatch.setattr(runtime_paths.os, "access", lambda *args, **kwargs: True)
    real_open = open
    local_prefix = str(local) + os.sep

    def deny_local_writes(file, *args, **kwargs):
        path_text = os.fspath(file)
        if isinstance(path_text, str) and path_text.startswith(local_prefix):
            raise PermissionError(13, "Access is denied", path_text)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", deny_local_writes)

    primary = local / "PerfCattle"
    assert runtime_paths.data_dir() == fake_home / "PerfCattle"
    assert not primary.exists()

    prepared = runtime_paths.prepare_runtime()
    assert prepared["active"] is True
    assert prepared["data_dir"] == str(fake_home / "PerfCattle")
    assert prepared["report_dir"] == str(fake_home / "PerfCattle" / "report")
    assert prepared["config_dir"] == str(fake_home / "PerfCattle" / "config")
    assert (fake_home / "PerfCattle" / "report").is_dir()
    assert (fake_home / "PerfCattle" / "config").is_dir()
    assert os.environ["PERFCATTLE_HOME"] == str(fake_home / "PerfCattle")
    assert not primary.exists()


def test_frozen_prepare_runtime_falls_back_when_primary_creation_fails(
    monkeypatch, tmp_path, isolated_perfcattle_env
):
    _not_frozen(monkeypatch)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "app" / "_internal"), raising=False)
    fake_home = tmp_path / "home"
    monkeypatch.setattr(runtime_paths, "_home_dir", lambda: fake_home)
    local = tmp_path / "localappdata"
    local.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(local))

    primary = local / "PerfCattle"
    real_ensure = runtime_paths.ensure_writable

    def fail_primary(path):
        target = Path(path)
        if target == primary or primary in target.parents:
            raise RuntimePathError("simulated ACL denial: '{}'".format(target))
        return real_ensure(path)

    monkeypatch.setattr(runtime_paths, "ensure_writable", fail_primary)
    # Bypass the selection-time probe to exercise the prepare_runtime() catch.
    monkeypatch.setattr(runtime_paths, "_probe_selectable_dir", lambda path: True)

    prepared = runtime_paths.prepare_runtime()
    assert prepared["data_dir"] == str(fake_home / "PerfCattle")
    assert prepared["report_dir"] == str(fake_home / "PerfCattle" / "report")
    assert prepared["config_dir"] == str(fake_home / "PerfCattle" / "config")
    assert (fake_home / "PerfCattle" / "report").is_dir()
    assert os.environ["PERFCATTLE_HOME"] == str(fake_home / "PerfCattle")
    assert not primary.exists()


def test_env_overrides_win_in_frozen_and_dev_modes(
    monkeypatch, tmp_path, isolated_perfcattle_env
):
    monkeypatch.chdir(tmp_path)
    _not_frozen(monkeypatch)
    home = tmp_path / "custom-home"
    reports = tmp_path / "custom-reports"
    config = tmp_path / "custom-config"
    monkeypatch.setenv("PERFCATTLE_HOME", str(home))
    monkeypatch.setenv("PERFCATTLE_REPORT_DIR", str(reports))
    monkeypatch.setenv("PERFCATTLE_CONFIG_DIR", str(config))

    assert runtime_paths.uses_data_home() is True
    assert runtime_paths.data_dir() == home
    assert runtime_paths.report_dir() == reports
    assert runtime_paths.config_dir() == config

    prepared = runtime_paths.prepare_runtime()
    assert prepared["active"] is True
    assert home.is_dir() and reports.is_dir() and config.is_dir()
    assert os.environ["PERFCATTLE_REPORT_DIR"] == str(reports)


def test_ensure_writable_creates_tree_and_rejects_unwritable_paths(tmp_path):
    target = tmp_path / "a" / "b" / "c"
    assert ensure_writable(target) == target
    assert target.is_dir()

    blocker = tmp_path / "file-path"
    blocker.write_text("not a dir", encoding="utf-8")
    with pytest.raises(RuntimePathError) as excinfo:
        ensure_writable(blocker)
    assert str(blocker) in str(excinfo.value)
    assert "directory" in str(excinfo.value).lower()

    with pytest.raises(RuntimePathError):
        ensure_writable(blocker / "child")


def test_report_manager_honors_report_dir_override(
    monkeypatch, tmp_path, isolated_perfcattle_env
):
    from perfcattle.report.manager import ReportManager

    monkeypatch.chdir(tmp_path)
    _not_frozen(monkeypatch)
    override = tmp_path / "custom-report"
    monkeypatch.setenv("PERFCATTLE_REPORT_DIR", str(override))

    manager = ReportManager()
    assert manager.report_dir == str(override)
    assert override.is_dir()


def test_report_manager_default_still_uses_cwd_report(
    monkeypatch, tmp_path, isolated_perfcattle_env
):
    from perfcattle.report.manager import ReportManager

    monkeypatch.chdir(tmp_path)
    _not_frozen(monkeypatch)
    manager = ReportManager()
    assert manager.report_dir == str(tmp_path / "report")
    assert (tmp_path / "report").is_dir()


def test_caches_follow_config_dir_override_without_breaking_legacy_default(
    monkeypatch, tmp_path, isolated_perfcattle_env
):
    from perfcattle.core.selection_cache import ApmSelectionCache
    from perfcattle.core.settings_cache import ApmSettingsCache

    old_selection = (ApmSelectionCache.CONFIG_DIR, ApmSelectionCache.CACHE_PATH)
    old_settings = (ApmSettingsCache.CONFIG_DIR, ApmSettingsCache.CACHE_PATH)
    try:
        monkeypatch.chdir(tmp_path)
        _not_frozen(monkeypatch)
        monkeypatch.setenv("PERFCATTLE_HOME", str(tmp_path / "home"))
        prepared = runtime_paths.prepare_runtime()
        config = Path(prepared["config_dir"])

        assert Path(ApmSelectionCache.CONFIG_DIR) == config
        assert Path(ApmSelectionCache.CACHE_PATH) == config / "apm_selection.json"
        assert Path(ApmSettingsCache.CONFIG_DIR) == config
        assert Path(ApmSettingsCache.CACHE_PATH) == config / "apm_settings.json"

        # Saving still works through the aligned paths.
        ApmSelectionCache.save_selection(
            platform="Android", device="serial", package_name="com.example.app"
        )
        ApmSettingsCache.save({"language": "en"})
        assert (config / "apm_selection.json").is_file()
        assert (config / "apm_settings.json").is_file()

        ApmSettingsCache.save({"language": "cn"})
    finally:
        ApmSelectionCache.CONFIG_DIR, ApmSelectionCache.CACHE_PATH = old_selection
        ApmSettingsCache.CONFIG_DIR, ApmSettingsCache.CACHE_PATH = old_settings


# ------------------------------------------------- bridge packaged resolution


def _make_packaged_layout(root: Path):
    internal = root / "_internal"
    native = internal / "native" / "gpu_engine"
    native.mkdir(parents=True)
    for name in NATIVE_BINARIES:
        (native / name).write_bytes(b"fake")
    exe = root / "PerfCattle.exe"
    exe.write_bytes(b"fake")
    return internal, native, exe


def test_bridge_resolves_packaged_native_engine_when_frozen(
    monkeypatch, tmp_path, isolated_perfcattle_env
):
    root = tmp_path / "dist" / "PerfCattle"
    internal, native, exe = _make_packaged_layout(root)
    _frozen(monkeypatch, internal, exe)

    bridge = NativeGpuBridge(env={})
    dirs = bridge._bin_dirs()
    assert native in dirs
    assert dirs.index(native) == 0

    assert bridge.capture_command() == [str(native / "gpu_capture.exe")]
    assert bridge.replay_command() == [str(native / "gpu_replay.exe")]
    assert bridge.find_hook_dll() == native / "perfcattle_gpu_hook.dll"
    assert bridge.hook_dll_path() == native / "perfcattle_gpu_hook.dll"

    seen = []

    class _Library:
        def engine_version(self):
            return 1

    bridge_with_lib = NativeGpuBridge(
        env={}, library_factory=lambda path: (seen.append(Path(path)) or _Library())
    )
    assert bridge_with_lib.engine_version() == 1
    assert seen == [native / "perfcattle_gpu.dll"]

    from perfcattle.gpu.controller import GpuCaptureController

    controller = GpuCaptureController(bridge=bridge)
    assert controller._resolve_hook_dll({}) == str(native / "perfcattle_gpu_hook.dll")


def test_bridge_packaged_resolution_supports_exe_dir_fallback(
    monkeypatch, tmp_path, isolated_perfcattle_env
):
    root = tmp_path / "portable"
    native = root / "native" / "gpu_engine"
    native.mkdir(parents=True)
    for name in NATIVE_BINARIES:
        (native / name).write_bytes(b"fake")
    exe = root / "PerfCattle.exe"
    exe.write_bytes(b"fake")
    # _MEIPASS points somewhere without binaries; exe-adjacent layout is used.
    external_internal = tmp_path / "other_internal"
    external_internal.mkdir()
    _frozen(monkeypatch, external_internal, exe)

    bridge = NativeGpuBridge(env={})
    assert bridge.capture_command() == [str(native / "gpu_capture.exe")]
    assert bridge.find_hook_dll() == native / "perfcattle_gpu_hook.dll"


def test_bridge_env_override_still_wins_when_frozen(
    monkeypatch, tmp_path, isolated_perfcattle_env
):
    root = tmp_path / "dist" / "PerfCattle"
    internal, native, exe = _make_packaged_layout(root)
    _frozen(monkeypatch, internal, exe)

    override = tmp_path / "env-bin"
    override.mkdir()
    (override / "gpu_capture.exe").write_bytes(b"fake")
    (override / "perfcattle_gpu_hook.dll").write_bytes(b"fake")
    bridge = NativeGpuBridge(
        env={"PERFCATTLE_GPU_BIN_DIR": str(override)}
    )
    assert bridge.capture_command() == [str(override / "gpu_capture.exe")]
    assert bridge.find_hook_dll() == override / "perfcattle_gpu_hook.dll"


def test_bridge_not_frozen_keeps_env_and_repo_discovery(
    monkeypatch, tmp_path, isolated_perfcattle_env
):
    _not_frozen(monkeypatch)
    monkeypatch.chdir(tmp_path)
    override = tmp_path / "custom-bin"
    override.mkdir()
    (override / "gpu_capture.exe").write_bytes(b"fake")
    (override / "gpu_replay.exe").write_bytes(b"fake")
    (override / "perfcattle_gpu_hook.dll").write_bytes(b"fake")
    bridge = NativeGpuBridge(env={"PERFCATTLE_GPU_BIN_DIR": str(override)})
    assert bridge.capture_command() == [str(override / "gpu_capture.exe")]
    assert bridge.replay_command() == [str(override / "gpu_replay.exe")]
    assert bridge.find_hook_dll() == override / "perfcattle_gpu_hook.dll"

    default_bridge = NativeGpuBridge(env={})
    native_build = NATIVE_BUILD
    if (native_build / "gpu_capture.exe").is_file():
        assert default_bridge.capture_command() == [
            str(native_build / "gpu_capture.exe")
        ]


def test_bridge_missing_packaged_binaries_give_clear_errors(
    monkeypatch, tmp_path, isolated_perfcattle_env
):
    internal = tmp_path / "app" / "_internal"
    internal.mkdir(parents=True)
    exe = tmp_path / "app" / "PerfCattle.exe"
    exe.write_bytes(b"fake")
    _frozen(monkeypatch, internal, exe)
    monkeypatch.setattr(bridge_module, "_repo_root", lambda: tmp_path / "repo")
    monkeypatch.chdir(tmp_path)

    bridge = NativeGpuBridge(env={})
    with pytest.raises(GpuBridgeError) as excinfo:
        bridge.capture_command()
    message = str(excinfo.value)
    assert "gpu_capture" in message
    assert str(internal / "native" / "gpu_engine") in message
    assert "PERFCATTLE_GPU_BIN_DIR" in message

    with pytest.raises(GpuBridgeError) as excinfo:
        bridge.replay_command()
    assert "gpu_replay" in str(excinfo.value)

    with pytest.raises(GpuBridgeError) as excinfo:
        bridge.hook_dll_path()
    assert "perfcattle_gpu_hook.dll" in str(excinfo.value)
    assert str(internal / "native" / "gpu_engine") in str(excinfo.value)

    with pytest.raises(GpuBridgeError) as excinfo:
        bridge._resolve_library_path()
    assert "perfcattle_gpu.dll" in str(excinfo.value)


# ------------------------------------------------------- spec / script contract


def test_spec_declares_product_layout_and_native_engine():
    text = SPEC_PATH.read_text(encoding="utf-8")
    assert "entry.py" in text
    assert 'APP_NAME = "PerfCattle"' in text
    assert 'CONTENTS_DIR = "_internal"' in text
    assert 'NATIVE_DEST = "native/gpu_engine"' in text
    for name in NATIVE_BINARIES:
        assert name in text
    assert "collect_data_files(" in text
    assert '"perfcattle"' in text
    assert "collect_submodules(" in text
    assert "perfcattle.view" in text and "perfcattle.web" in text
    assert "perfcattle.collector.ios_modern_worker" in text
    assert "console=False" in text
    assert "contents_directory=CONTENTS_DIR" in text
    assert '"assets/" + asset_name' in text or "'assets/' + asset_name" in text
    assert "d3d11_triangle" not in text


def test_build_script_runs_native_pyinstaller_verify_smoke_and_zip():
    text = BUILD_SCRIPT.read_text(encoding="utf-8")
    assert "check_native_toolchain.ps1" in text
    assert "cmake --build" in text or "--build" in text
    assert "packaging/windows/perfcattle.spec" in text or "$specPath" in text
    assert "PyInstaller" in text
    assert "--noconfirm" in text and "--clean" in text
    assert "qwindows.dll" in text
    assert "perfcattle_gpu.dll" in text
    assert "--self-test" in text
    assert "--self-test-output" in text
    assert "Start-Process" in text and "-Wait" in text
    assert "gpu_probe" in text
    assert "Compress-Archive" in text
    assert "PerfCattle-{0}-windows-x64.zip" in text
    assert "SkipNativeBuild" in text and "SkipSmoke" in text
    assert "-DBUILD_TESTING=OFF" in text
    assert "signtool" in text.lower() or "signing" in text.lower()


def test_readme_documents_signing_runtime_dirs_and_limitations():
    text = README_PATH.read_text(encoding="utf-8")
    assert "--self-test" in text
    assert "LOCALAPPDATA" in text
    assert "PERFCATTLE_HOME" in text
    assert "PERFCATTLE_REPORT_DIR" in text
    assert "PERFCATTLE_CONFIG_DIR" in text
    assert "signtool" in text
    assert "Authenticode" in text
    assert "RenderDoc" in text
    assert "D3D11" in text
    assert "FETCHCONTENT_SOURCE_DIR_GOOGLETEST" in text
    assert "BUILD_TESTING=OFF" in text
    assert "packaging/windows/build.ps1" in text
    assert "native/gpu_engine" in text
    assert "PerfCattle-<version>-windows-x64.zip" in text


def test_entry_script_calls_desktop_main_and_packaging_metadata():
    entry = ENTRY_PATH.read_text(encoding="utf-8")
    assert "perfcattle.desktop.app" in entry
    assert "main" in entry
    setup = (REPO_ROOT / "setup.py").read_text(encoding="utf-8")
    assert "extras_require" in setup
    assert "pyinstaller>=6" in setup
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "!packaging/windows/*.spec" in gitignore
    assert "packaging/windows/build/" in gitignore
    assert "dist/" in gitignore


# ------------------------------------------------------------------ self-test


def _clean_subprocess_env(home: str) -> dict:
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("PERFCATTLE_") and key != "PERFCATTLE_HOME":
            env.pop(key, None)
    env["PERFCATTLE_HOME"] = home
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return env


@pytest.mark.skipif(
    not (NATIVE_BUILD / "gpu_capture.exe").is_file(),
    reason="native GPU engine is not built",
)
def test_source_self_test_runs_headless_and_creates_runtime_dirs(tmp_path):
    home = tmp_path / "perfcattle-home"
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    result = subprocess.run(
        [sys.executable, "-m", "perfcattle.desktop", "--self-test"],
        cwd=str(cwd),
        env=_clean_subprocess_env(str(home)),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    from perfcattle import __version__

    assert payload["ok"] is True
    assert payload["version"] == __version__
    assert payload["frozen"] is False
    assert Path(payload["report_dir"]) == home / "report"
    assert Path(payload["config_dir"]) == home / "config"
    assert (home / "report").is_dir()
    assert (home / "config").is_dir()
    assert payload["logging_ok"] is True
    assert Path(payload["log_file"]) == home / "logs" / "perfcattle.log"
    assert (home / "logs" / "perfcattle.log").is_file()
    _assert_self_test_gpu_probe(payload)
    # No legacy report directory is created in the working directory.
    assert not (cwd / "report").exists()


@pytest.mark.skipif(
    not (NATIVE_BUILD / "gpu_capture.exe").is_file(),
    reason="native GPU engine is not built",
)
def test_source_self_test_without_home_reports_legacy_dirs_without_creating(
    tmp_path,
):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("PERFCATTLE_"):
            env.pop(key, None)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    result = subprocess.run(
        [sys.executable, "-m", "perfcattle.desktop", "--self-test"],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert payload["frozen"] is False
    assert Path(payload["data_dir"]) == cwd
    assert Path(payload["report_dir"]) == cwd / "report"
    assert Path(payload["config_dir"]) == home / ".perfcattle"
    _assert_self_test_gpu_probe(payload)
    assert not (cwd / "report").exists()
    assert not (home / ".perfcattle").exists()


def test_self_test_failure_paths_report_nonzero_with_json(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("file, not a directory", encoding="utf-8")
    output_path = tmp_path / "smoke.json"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "perfcattle.desktop",
            "--self-test",
            "--self-test-output",
            str(output_path),
        ],
        cwd=str(tmp_path),
        env=_clean_subprocess_env(str(blocker)),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode != 0
    assert output_path.is_file()
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["ok"] is False
    assert payload["error"]
    assert str(blocker) in payload["error"]
    stderr_payload = json.loads(result.stderr.strip().splitlines()[-1])
    assert stderr_payload["ok"] is False


def test_self_test_flag_detected_for_sys_argv_and_programmatic_args(monkeypatch):
    from perfcattle.desktop import app as desktop_app

    calls = []

    def fake_self_test(args):
        calls.append(list(args))
        return 0

    monkeypatch.setattr(desktop_app, "_run_self_test", fake_self_test)

    assert desktop_app.main(["--self-test"]) == 0
    assert (
        desktop_app.main(
            ["PerfCattle.exe", "--self-test", "--self-test-output", "x.json"]
        )
        == 0
    )
    assert desktop_app.main(["--self-test-output", "x.json", "--self-test"]) == 0
    assert calls == [
        ["--self-test"],
        ["PerfCattle.exe", "--self-test", "--self-test-output", "x.json"],
        ["--self-test-output", "x.json", "--self-test"],
    ]


def test_self_test_output_file_is_written(tmp_path):
    if not (NATIVE_BUILD / "gpu_capture.exe").is_file():
        pytest.skip("native GPU engine is not built")
    home = tmp_path / "home"
    output_path = tmp_path / "nested" / "smoke-result.json"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "perfcattle.desktop",
            "--self-test",
            f"--self-test-output={output_path}",
        ],
        cwd=str(tmp_path),
        env=_clean_subprocess_env(str(home)),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert json.loads(result.stdout.strip().splitlines()[-1])["ok"] is True


# ------------------------------------------------------------ built artifact


@pytest.mark.skipif(not DIST_EXE.is_file(), reason="packaged build not present in dist/")
def test_built_layout_contains_portable_app_and_native_engine():
    internal = DIST_APP_DIR / "_internal"
    assert internal.is_dir()
    for relative in (
        "native/gpu_engine/perfcattle_gpu.dll",
        "native/gpu_engine/perfcattle_gpu_hook.dll",
        "native/gpu_engine/gpu_capture.exe",
        "native/gpu_engine/gpu_replay.exe",
        "native/gpu_engine/gpu_android.exe",
        "perfcattle/assets/adb/windows/adb.exe",
        "perfcattle/assets/unity/PerfCattleCapture.cs",
        "perfcattle/assets/report_template/android.html",
        "perfcattle/core/config.json",
        "assets/adb/windows/adb.exe",
        "assets/unity/PerfCattleCapture.cs",
        "assets/android/gpu/perfcattle-gpulayer.apk",
        "assets/android/gpu/perfcattle-gleslayer.apk",
    ):
        assert (internal / relative).is_file(), relative
    plugins = list(internal.rglob("qwindows.dll"))
    assert plugins, "Qt Windows platform plugin qwindows.dll missing"
    assert not (internal / "native" / "gpu_engine" / "d3d11_triangle.exe").exists()


@pytest.mark.skipif(not DIST_EXE.is_file(), reason="packaged build not present in dist/")
def test_built_executable_self_test_succeeds(tmp_path):
    home = tmp_path / "portable-home"
    output_path = tmp_path / "smoke.json"
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("PERFCATTLE_"):
            env.pop(key, None)
    env["PERFCATTLE_HOME"] = str(home)
    result = subprocess.run(
        [
            str(DIST_EXE),
            "--self-test",
            "--self-test-output",
            str(output_path),
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, (
        "packaged self-test failed: rc={} stderr={!r} file={!r}".format(
            result.returncode,
            result.stderr,
            output_path.read_text(encoding="utf-8") if output_path.is_file() else "",
        )
    )
    assert output_path.is_file()
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    from perfcattle import __version__

    assert payload["ok"] is True
    assert payload["frozen"] is True
    assert payload["version"] == __version__
    assert Path(payload["report_dir"]) == home / "report"
    assert Path(payload["config_dir"]) == home / "config"
    assert (home / "report").is_dir()
    assert payload.get("logging_ok") is True
    assert (home / "logs" / "perfcattle.log").is_file()
    _assert_self_test_gpu_probe(payload)


@pytest.mark.skipif(not DIST_EXE.is_file(), reason="packaged build not present in dist/")
def test_built_zip_artifact_exists():
    from perfcattle import __version__

    zip_path = REPO_ROOT / "dist" / (
        "PerfCattle-{}-windows-x64.zip".format(__version__)
    )
    assert zip_path.is_file()
    assert zip_path.stat().st_size > 1024 * 1024
