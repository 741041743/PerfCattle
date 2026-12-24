"""Report package export excludes raw 1-second logs but keeps a manifest."""
import json
import os
import zipfile

from perfcattle.report.package_export import ReportPackageExporter
from perfcattle.report.manager import ReportStore
from tests.test_compare_export import _write_report
from tests.test_unity_hotspots import _stream


def test_single_report_export_excludes_raw_logs_but_keeps_manifest(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "report").mkdir()
    store = ReportStore()
    report_dir = tmp_path / "report"
    raw_path = _stream(tmp_path)
    _write_report(report_dir, "run_a", raw_path=raw_path)

    exporter = ReportPackageExporter(log_io=store)
    result = exporter.export("Android", "run_a")

    assert result["package"] is True
    root = "run_a_export/"
    with zipfile.ZipFile(result["path"]) as bundle:
        names = set(bundle.namelist())
        # 1 秒采样的原始日志不再打入导出包。
        for name in (
            "cpu_app.log",
            "cpu_sys.log",
            "mem_total.log",
            "fps.log",
            "unity_stats.log",
            "gpu_stats.log",
        ):
            assert root + name not in names, name

        # 汇总、元信息与逐帧 Unity 数据保留，且都挂在同名根目录下。
        for name in (
            "run_a.xls",
            "result.json",
            "manifest.json",
            "unity/profiler.raw",
            "unity/profiler.json",
            "unity/meta.json",
        ):
            assert root + name in names, name

        manifest = json.loads(bundle.read(root + "manifest.json").decode("utf-8"))
        assert manifest["format"] == "perfcattle-report-manifest"
        assert manifest["root"] == "run_a_export"
        paths = {entry["path"] for entry in manifest["files"]}
        assert root + "run_a.xls" in paths
        assert root + "unity/profiler.raw" in paths
        assert root + "cpu_app.log" not in paths


# ------------------------------------------------------------ GPU captures


def _gpu_document():
    return {
        "format": "perfcattle-gpu-capture",
        "format_version": 1,
        "api": "d3d11",
        "adapter": {"vendor_id": 1, "device_id": 2, "description": "GPU"},
        "frame": {"index": 0, "begin_ns": 100, "end_ns": 200},
        "resources": [{"id": 1, "kind": "buffer", "name": "vb", "length": 16}],
        "events": [
            {
                "index": 0,
                "kind": "draw",
                "name": "Draw",
                "timestamp_ns": 150,
                "details": {},
            }
        ],
        "warnings": [],
        "complete": True,
    }


def _write_gpu_capture(scene_dir):
    from tests.gpu_capture_helpers import write_capture_files

    doc = _gpu_document()
    repo = scene_dir / "gpu"
    repo.mkdir(parents=True, exist_ok=True)
    write_capture_files(repo / "gpu_cap", doc, replay={"supported": False})
    (repo / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "captures": [
                    {
                        "name": "gpu_cap",
                        "kind": "gpu",
                        "path": "gpu/gpu_cap/capture.json",
                        "complete": True,
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def test_gpu_only_scene_exports_zip_with_capture_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "report").mkdir()
    store = ReportStore()
    report_dir = tmp_path / "report"
    scene_dir = _write_report(
        report_dir, "gpu_scene", platform="Windows", model="gpu", unity_stats=False
    )
    _write_gpu_capture(scene_dir)

    exporter = ReportPackageExporter(log_io=store)
    result = exporter.export("Windows", "gpu_scene")

    assert result["package"] is True
    assert result["path"].endswith(".zip")
    assert sorted(result["gpu_files"]) == sorted(
        [
            "gpu/gpu_cap/capture.pccap",
            "gpu/gpu_cap/capture.json",
            "gpu/gpu_cap/replay.json",
            "gpu/manifest.json",
        ]
    )
    root = "gpu_scene_export/"
    with zipfile.ZipFile(result["path"]) as bundle:
        names = set(bundle.namelist())
        for relative in result["gpu_files"]:
            assert root + relative in names, relative
        manifest = json.loads(bundle.read(root + "manifest.json").decode("utf-8"))
        paths = {entry["path"] for entry in manifest["files"]}
        for relative in result["gpu_files"]:
            assert root + relative in paths, relative
        readme = bundle.read(root + "EXPORT_README.txt").decode("utf-8")
        assert "GPU 抓帧" in readme
        assert "gpu/gpu_cap/capture.pccap" in readme
        assert "gpu/gpu_cap/capture.json" in readme
        assert "gpu/gpu_cap/replay.json" in readme


def test_mixed_scene_export_includes_unity_and_gpu_captures(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "report").mkdir()
    store = ReportStore()
    report_dir = tmp_path / "report"
    raw_path = _stream(tmp_path)
    scene_dir = _write_report(report_dir, "mixed_scene", raw_path=raw_path)
    _write_gpu_capture(scene_dir)

    exporter = ReportPackageExporter(log_io=store)
    result = exporter.export("Android", "mixed_scene")

    assert result["package"] is True
    assert "unity/profiler.raw" in result["unity_files"]
    assert "gpu/gpu_cap/capture.pccap" in result["gpu_files"]
    root = "mixed_scene_export/"
    with zipfile.ZipFile(result["path"]) as bundle:
        names = set(bundle.namelist())
        for relative in (
            "unity/profiler.raw",
            "gpu/manifest.json",
            "gpu/gpu_cap/capture.pccap",
            "gpu/gpu_cap/capture.json",
            "gpu/gpu_cap/replay.json",
        ):
            assert root + relative in names, relative


def test_compare_export_includes_gpu_capture_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "report").mkdir()
    store = ReportStore()
    report_dir = tmp_path / "report"
    raw_path = _stream(tmp_path)
    for scene in ("run_a", "run_b"):
        scene_dir = _write_report(report_dir, scene, raw_path=raw_path)
        _write_gpu_capture(scene_dir)

    result = store.export_compare("Android", ["run_a", "run_b"])

    assert result["package"] is True
    root = os.path.splitext(os.path.basename(result["path"]))[0] + "/"
    with zipfile.ZipFile(result["path"]) as bundle:
        names = set(bundle.namelist())
        for scene in ("run_a", "run_b"):
            for relative in (
                "gpu/manifest.json",
                "gpu/gpu_cap/capture.pccap",
                "gpu/gpu_cap/capture.json",
                "gpu/gpu_cap/replay.json",
            ):
                assert root + "scenes/{}/{}".format(scene, relative) in names
        readme = bundle.read(root + "README.txt").decode("utf-8")
        assert "gpu/manifest.json" in readme
        assert "capture.pccap" in readme
