# -*- encoding: utf-8 -*-
"""Static and packaging checks for multi-ABI Android artifacts."""
from __future__ import annotations

import struct
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ANDROID_DIR = REPO_ROOT / "native" / "build" / "android"
BUILD_SCRIPT = (
    REPO_ROOT / "native" / "gpu_engine" / "android" / "build_android.ps1"
)

APK_LIBS = {
    "perfcattle-gpulayer.apk": "libVkLayer_perfcattle_capture.so",
    "perfcattle-vulkantest.apk": "libgputest.so",
    "perfcattle-gleslayer.apk": "libGLESLayer_perfcattle_capture.so",
    "perfcattle-gltest.apk": "libgltest.so",
}
EXPECTED_ABIS = {
    "arm64-v8a": (2, 183),  # ELFCLASS64, EM_AARCH64
    "armeabi-v7a": (1, 40),  # ELFCLASS32, EM_ARM
}


def test_build_script_builds_and_packages_both_abis():
    script = BUILD_SCRIPT.read_text(encoding="utf-8")
    assert "[string[]]$Abis" in script
    assert "arm64-v8a" in script
    assert "armeabi-v7a" in script
    # Per-ABI build directories and CMake arguments.
    assert "native\\build-android-$abi" in script
    assert "-DANDROID_ABI=$abi" in script
    assert "-DANDROID_PLATFORM=android-24" in script
    # Each APK gets one native library entry per built ABI, and the script
    # verifies every ABI entry after packaging.
    assert 'lib/$abi/' in script
    assert "Test-ZipEntry" in script
    assert "Verified ABI entries" in script


def test_layer_manifests_are_force_queryable_for_android_11_targets():
    for relative in (
        "native/gpu_engine/android/AndroidManifest.xml",
        "native/gpu_engine/android/gleslayer/AndroidManifest.xml",
    ):
        text = (REPO_ROOT / relative).read_text(encoding="utf-8")
        assert 'android:forceQueryable="true"' in text
        assert 'package="com.perfcattle.' in text


def test_built_apks_contain_both_abis():
    apks = [ANDROID_DIR / name for name in APK_LIBS]
    if not all(path.is_file() for path in apks):
        pytest.skip(
            "Android APKs not built; run "
            "native/gpu_engine/android/build_android.ps1"
        )

    for apk_path in apks:
        lib_name = APK_LIBS[apk_path.name]
        with zipfile.ZipFile(apk_path) as archive:
            names = set(archive.namelist())
            lib_dirs = {
                name.split("/")[1] for name in names if name.startswith("lib/")
            }
            assert lib_dirs == set(EXPECTED_ABIS), (
                f"{apk_path.name} ABI directories: {sorted(lib_dirs)}"
            )
            for abi, (elf_class, machine) in EXPECTED_ABIS.items():
                entry = f"lib/{abi}/{lib_name}"
                assert entry in names, f"{apk_path.name} missing {entry}"
                data = archive.read(entry)
                assert data[:4] == b"\x7fELF", f"{entry} is not an ELF file"
                assert data[4] == elf_class, (
                    f"{entry} ELF class {data[4]} != {elf_class}"
                )
                actual_machine = struct.unpack_from("<H", data, 18)[0]
                assert actual_machine == machine, (
                    f"{entry} machine {actual_machine} != {machine}"
                )
                assert len(data) > 1024, f"{entry} looks truncated"
            assert "AndroidManifest.xml" in names


def test_per_abi_library_directories_present():
    if not (ANDROID_DIR / "perfcattle-gpulayer.apk").is_file():
        pytest.skip(
            "Android APKs not built; run "
            "native/gpu_engine/android/build_android.ps1"
        )
    for abi in EXPECTED_ABIS:
        lib_dir = ANDROID_DIR / "lib" / abi
        for lib_name in set(APK_LIBS.values()):
            path = lib_dir / lib_name
            assert path.is_file(), f"missing per-ABI artifact: {path}"
            assert path.read_bytes()[:4] == b"\x7fELF"
