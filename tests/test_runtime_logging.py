# -*- encoding: utf-8 -*-
"""Runtime logging behavior tests."""
import io
import logging

from perfcattle.core.logging_config import (
    STARTUP_LOG_ATTR,
    ConsoleLogFilter,
    SafeRotatingFileHandler,
    TeeStdout,
    _set_console_level,
)


def _log_record(level, message, **extra):
    record = logging.LogRecord(
        name="tests.runtime_logging.record",
        level=level,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=(),
        exc_info=None,
    )
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_console_logging_keeps_startup_logs_and_errors_only():
    logger = logging.getLogger("tests.runtime_logging.console")
    original_handlers = logger.handlers[:]
    original_level = logger.level
    original_propagate = logger.propagate
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)

    try:
        for existing_handler in logger.handlers[:]:
            logger.removeHandler(existing_handler)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False

        _set_console_level(logger)
        _set_console_level(logger)

        logger.info("regular info")
        logger.warning("regular warning")
        logger.info("startup info", extra={STARTUP_LOG_ATTR: True})
        logger.error("regular error")

        console_filter = handler.filters[0]
        console_filter.level = logging.WARNING
        assert console_filter.filter(_log_record(logging.WARNING, "plain warning"))
        assert not console_filter.filter(_log_record(logging.INFO, "plain info"))

        output = stream.getvalue()
        assert "regular info" not in output
        assert "regular warning" not in output
        assert "startup info" in output
        assert "regular error" in output
        assert sum(isinstance(f, ConsoleLogFilter) for f in handler.filters) == 1
    finally:
        logger.removeHandler(handler)
        handler.close()
        for original_handler in original_handlers:
            logger.addHandler(original_handler)
        logger.setLevel(original_level)
        logger.propagate = original_propagate


def test_rollover_works_while_tee_holds_the_log_open(tmp_path):
    log_path = tmp_path / "perfcattle.log"
    tee = TeeStdout(io.StringIO(), str(log_path))
    handler = SafeRotatingFileHandler(
        str(log_path), maxBytes=200, backupCount=2, encoding="utf-8"
    )
    try:
        for index in range(10):
            handler.emit(_log_record(logging.INFO, "line %d %s" % (index, "x" * 60)))
        tee.write("stdout line\n")
        tee.flush()

        assert (tmp_path / "perfcattle.log.1").exists()
        assert log_path.read_text(encoding="utf-8")
    finally:
        tee._file.close()
        handler.close()


def test_rollover_failure_backs_off_instead_of_raising(tmp_path, monkeypatch):
    log_path = tmp_path / "perfcattle.log"
    handler = SafeRotatingFileHandler(
        str(log_path), maxBytes=10, backupCount=1, encoding="utf-8"
    )
    attempts = []

    def failing_rotate(source, dest):
        attempts.append(dest)
        raise PermissionError("locked")

    monkeypatch.setattr(handler, "rotate", failing_rotate)
    try:
        handler.emit(_log_record(logging.INFO, "first message that is long enough"))
        handler.emit(_log_record(logging.INFO, "second message while backing off"))

        assert len(attempts) == 1
        assert "second message while backing off" in log_path.read_text(
            encoding="utf-8"
        )
    finally:
        handler.close()


def test_desktop_main_initializes_runtime_file_logging_without_stdout_tee(
    monkeypatch, tmp_path
):
    from perfcattle.desktop import app as desktop_app

    home = tmp_path / "home"
    monkeypatch.setenv("PERFCATTLE_HOME", str(home))
    # prepare_runtime() publishes these directly; register them with
    # monkeypatch as well so no PERFCATTLE_* env leaks into later tests.
    monkeypatch.setenv("PERFCATTLE_REPORT_DIR", str(home / "report"))
    monkeypatch.setenv("PERFCATTLE_CONFIG_DIR", str(home / "config"))
    calls = []

    def fake_setup(log_file=None, tee_stdout=True, stdout_to_console=False):
        calls.append((log_file, tee_stdout, stdout_to_console))
        return log_file

    import perfcattle.core.logging_config as logging_config

    monkeypatch.setattr(logging_config, "setup_runtime_logging", fake_setup)
    # Stop before Qt import so the test only covers logging initialization.
    monkeypatch.setitem(__import__("sys").modules, "PySide6", None)
    monkeypatch.setitem(__import__("sys").modules, "PySide6.QtWidgets", None)
    code = desktop_app.main([])
    assert code == 2
    assert calls
    log_file, tee_stdout, stdout_to_console = calls[-1]
    assert log_file == str(home / "logs" / "perfcattle.log")
    assert tee_stdout is False
    assert stdout_to_console is False
