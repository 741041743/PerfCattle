"""Desktop application entry point with a friendly PySide6 import guard."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import traceback

PYSIDE_MISSING_MESSAGE = (
    "PerfCattle desktop requires PySide6. "
    "Install it with: pip install PySide6-Essentials"
)

SELF_TEST_FLAG = "--self-test"
SELF_TEST_OUTPUT_FLAG = "--self-test-output"


def _ensure_text_stream(name):
    """Return a writable text stream or ``None`` (windowed exe has no console)."""
    stream = getattr(sys, name, None)
    if stream is None:
        return None
    try:
        if stream.closed:
            return None
    except Exception:
        pass
    return stream


def _write_line(stream_name, text):
    stream = _ensure_text_stream(stream_name)
    if stream is None:
        return False
    try:
        stream.write(text + "\n")
        stream.flush()
        return True
    except Exception:
        return False


def _parse_self_test_args(args):
    output_path = None
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == SELF_TEST_OUTPUT_FLAG:
            if index + 1 < len(args):
                output_path = args[index + 1]
                index += 2
                continue
        elif arg.startswith(SELF_TEST_OUTPUT_FLAG + "="):
            output_path = arg.split("=", 1)[1]
        index += 1
    return output_path


def _redirect_inactive_self_test_dirs():
    """Keep source-mode smoke imports from creating cwd/report or ~/.perfcattle."""
    root = tempfile.mkdtemp(prefix="perfcattle-self-test-")
    keys = ("PERFCATTLE_REPORT_DIR", "PERFCATTLE_CONFIG_DIR")
    previous = {key: os.environ.get(key) for key in keys}
    os.environ["PERFCATTLE_REPORT_DIR"] = os.path.join(root, "report")
    os.environ["PERFCATTLE_CONFIG_DIR"] = os.path.join(root, "config")
    return root, previous


def _restore_self_test_dirs(root, previous):
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    shutil.rmtree(root, ignore_errors=True)


def _write_output_file(path, line):
    if not path:
        return None
    try:
        target = os.path.abspath(os.path.expanduser(str(path)))
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(line + "\n")
        return target
    except OSError as exc:
        _write_line("stderr", "PerfCattle self-test could not write '{}': {}".format(path, exc))
        return None


def _run_self_test(args):
    """Headless smoke test: prepare runtime dirs and probe D3D11.

    Runs without creating a QApplication (and without requiring a display), so
    a packaged windowed executable or CI can validate the bundle. The result
    JSON is written to stdout when available and, optionally, to the file given
    by ``--self-test-output <path>``.
    """
    from perfcattle import __version__
    from perfcattle.core import runtime_paths

    output_path = _parse_self_test_args(args)
    result = {"ok": False, "version": __version__}
    redirect = None

    try:
        prepared = runtime_paths.prepare_runtime()
        if prepared["active"]:
            data = runtime_paths.ensure_writable(prepared["data_dir"])
            report = runtime_paths.ensure_writable(prepared["report_dir"])
            config = runtime_paths.ensure_writable(prepared["config_dir"])
        else:
            # Source-mode smoke without PERFCATTLE_HOME keeps the legacy
            # defaults without creating cwd/report or ~/.perfcattle. The
            # imported service still constructs a legacy ReportStore, so
            # redirect its report/config paths to a temporary directory.
            data = prepared["data_dir"]
            report = prepared["report_dir"]
            config = prepared["config_dir"]
            redirect = _redirect_inactive_self_test_dirs()
        result.update(
            {
                "frozen": runtime_paths.is_frozen(),
                "data_dir": str(data),
                "report_dir": str(report),
                "config_dir": str(config),
                "gpu_probe": {"available": False},
            }
        )

        logging_ok = False
        log_path = os.path.join(str(data), "logs", "perfcattle.log")
        try:
            from perfcattle.core.logging_config import setup_runtime_logging

            setup_runtime_logging(log_file=log_path, tee_stdout=False)
            logging_ok = os.path.isfile(log_path)
            result["log_file"] = log_path
        except Exception as exc:
            result["log_file"] = log_path
            result["logging_error"] = str(exc)
            logging_ok = False

        service = None
        try:
            from perfcattle.application.service import PerfCattleService

            service = PerfCattleService()
            probe = service.gpu_probe("d3d11")
            if not isinstance(probe, dict):
                probe = {"available": False, "error": "invalid probe result"}
            probe_completed = True
            result["gpu_probe"] = probe
        except Exception as exc:
            probe_completed = False
            result["gpu_probe"] = {"available": False, "error": str(exc)}
            result["error"] = str(exc)
        finally:
            if service is not None:
                try:
                    service.gpu_shutdown()
                except Exception:
                    pass
            if redirect is not None:
                _restore_self_test_dirs(*redirect)
                redirect = None
        result["logging_ok"] = bool(logging_ok)
        result["ok"] = bool(probe_completed and logging_ok)
        exit_code = 0 if result["ok"] else 1
    except Exception as exc:
        if redirect is not None:
            _restore_self_test_dirs(*redirect)
        result["error"] = str(exc)
        line = json.dumps(result, ensure_ascii=False)
        _write_line("stderr", line)
        _write_output_file(output_path, line)
        return 1

    line = json.dumps(result, ensure_ascii=False)
    _write_line("stdout", line)
    _write_output_file(output_path, line)
    if exit_code != 0:
        _write_line(
            "stderr",
            result.get("error")
            or result.get("logging_error")
            or "GPU probe or runtime logging check failed",
        )
    return exit_code


def main(argv=None):
    """Run the desktop application and return a process exit code."""
    args = list(sys.argv if argv is None else argv)
    if SELF_TEST_FLAG in args:
        return _run_self_test(args)

    try:
        from perfcattle.core.runtime_paths import prepare_runtime

        prepared = prepare_runtime()
        log_path = os.path.join(
            str(prepared.get("data_dir") or ""), "logs", "perfcattle.log"
        )
        try:
            from perfcattle.core.logging_config import setup_runtime_logging

            # GUI (windowed) builds have no console on which to tee stdout.
            setup_runtime_logging(log_file=log_path, tee_stdout=False)
        except Exception:
            traceback.print_exc()
    except Exception:
        traceback.print_exc()
        return 1

    try:
        from PySide6.QtWidgets import QApplication
    except ImportError:
        print(PYSIDE_MISSING_MESSAGE, file=sys.stderr)
        return 2

    service = None
    try:
        from perfcattle.application.service import PerfCattleService
        from perfcattle.desktop.main_window import MainWindow
        from perfcattle.desktop.service import DesktopService

        app = QApplication.instance() or QApplication(args)
        app.setApplicationName("PerfCattle")
        app.setOrganizationName("PerfCattle")
        core = PerfCattleService()
        service = DesktopService(core)
        window = MainWindow(service)
        window.show()
        return int(app.exec())
    except Exception:
        traceback.print_exc()
        return 1
    finally:
        if service is not None:
            try:
                service.close()
            except Exception:
                try:
                    from logzero import logger

                    logger.exception("failed to close desktop service")
                except Exception:
                    pass
            # The event loop has already exited; wait for the dispatched
            # shutdown stop worker so it finishes before process exit.
            wait_for_shutdown = getattr(service, "wait_for_shutdown", None)
            if callable(wait_for_shutdown):
                try:
                    wait_for_shutdown()
                except Exception:
                    try:
                        from logzero import logger

                        logger.exception("failed to wait for desktop shutdown")
                    except Exception:
                        pass


if __name__ == "__main__":
    raise SystemExit(main())
