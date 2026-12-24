# -*- encoding: utf-8 -*-
"""Writable runtime directory selection for dev and frozen desktop builds.

The Flask web entry keeps its historical working-directory behaviour. The
frozen Windows desktop build may be installed under a read-only location such
as ``Program Files``, so runtime state (reports, settings caches, logs) moves
to a per-user writable directory instead.

Environment overrides (highest precedence):

* ``PERFCATTLE_HOME`` -- data home; also enables the data-home layout when
  running from source (used by smoke tests and portable installs).
* ``PERFCATTLE_REPORT_DIR`` -- report directory.
* ``PERFCATTLE_CONFIG_DIR`` -- settings/selection cache directory.
"""
from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

ENV_HOME = "PERFCATTLE_HOME"
ENV_REPORT_DIR = "PERFCATTLE_REPORT_DIR"
ENV_CONFIG_DIR = "PERFCATTLE_CONFIG_DIR"

_LOCALAPPDATA = "LOCALAPPDATA"
_APP_DIR_NAME = "PerfCattle"


class RuntimePathError(RuntimeError):
    """Raised when a required runtime directory cannot be created/written."""


def is_frozen() -> bool:
    """True when running from a PyInstaller bundle."""
    return bool(getattr(sys, "frozen", False)) or bool(
        getattr(sys, "_MEIPASS", None)
    )


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name)
    if not value or not str(value).strip():
        return None
    return Path(os.path.expanduser(str(value).strip()))


def uses_data_home() -> bool:
    """True when runtime state should live under a writable data home."""
    return is_frozen() or _env_path(ENV_HOME) is not None


def _home_dir() -> Path:
    return Path.home()


def _looks_writable(path: Path) -> bool:
    """Best-effort writability check that does not create directories."""
    try:
        if path.exists():
            return path.is_dir() and os.access(str(path), os.W_OK)
        parent = path.parent
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        return parent.is_dir() and os.access(str(parent), os.W_OK)
    except OSError:
        return False


def data_dir() -> Path:
    """Directory that holds reports, config caches and logs in packaged mode.

    Precedence: ``PERFCATTLE_HOME`` > ``%LOCALAPPDATA%\\PerfCattle`` (frozen,
    falling back to ``~/PerfCattle`` when missing or unwritable) > current
    working directory (dev/test default).
    """
    override = _env_path(ENV_HOME)
    if override is not None:
        return override
    if is_frozen():
        local_appdata = os.environ.get(_LOCALAPPDATA)
        if local_appdata and local_appdata.strip():
            primary = Path(local_appdata.strip()) / _APP_DIR_NAME
            if _looks_writable(primary):
                return primary
        return _home_dir() / _APP_DIR_NAME
    return Path(os.getcwd())


def report_dir() -> Path:
    """Report directory.

    ``PERFCATTLE_REPORT_DIR`` wins; packaged/data-home mode uses
    ``<data_dir>/report``; development falls back to ``cwd/report``.
    """
    override = _env_path(ENV_REPORT_DIR)
    if override is not None:
        return override
    if uses_data_home():
        return data_dir() / "report"
    return Path(os.getcwd()) / "report"


def config_dir() -> Path:
    """Settings/selection cache directory.

    ``PERFCATTLE_CONFIG_DIR`` wins; packaged/data-home mode uses
    ``<data_dir>/config``; development keeps ``~/.perfcattle``.
    """
    override = _env_path(ENV_CONFIG_DIR)
    if override is not None:
        return override
    if uses_data_home():
        return data_dir() / "config"
    return _home_dir() / ".perfcattle"


def ensure_writable(path: str | os.PathLike) -> Path:
    """Create ``path`` (recursively) and verify a file can be written there."""
    directory = Path(path)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimePathError(
            "cannot create runtime directory '{}': {}".format(directory, exc)
        ) from exc
    if not directory.is_dir():
        raise RuntimePathError(
            "runtime path is not a directory: '{}'".format(directory)
        )
    probe = directory / ".perfcattle-write-test-{}-{}".format(
        os.getpid(), uuid.uuid4().hex
    )
    try:
        with open(probe, "w", encoding="utf-8") as handle:
            handle.write("ok")
        probe.unlink()
    except OSError as exc:
        try:
            if probe.exists():
                probe.unlink()
        except OSError:
            pass
        raise RuntimePathError(
            "runtime directory is not writable: '{}': {}".format(directory, exc)
        ) from exc
    return directory


def _align_caches(config: Path) -> None:
    """Point already-imported cache classes at the resolved config directory."""
    for module_name, class_name, filename in (
        ("perfcattle.core.selection_cache", "ApmSelectionCache", "apm_selection.json"),
        ("perfcattle.core.settings_cache", "ApmSettingsCache", "apm_settings.json"),
    ):
        module = sys.modules.get(module_name)
        if module is None:
            continue
        cls = getattr(module, class_name, None)
        if cls is None:
            continue
        try:
            cls.CONFIG_DIR = str(config)
            cls.CACHE_PATH = str(config / filename)
        except Exception:  # pragma: no cover - defensive against odd doubles
            continue


def prepare_runtime() -> dict:
    """Prepare writable runtime directories and publish them through env vars.

    In frozen builds (or when ``PERFCATTLE_HOME`` is set) the data, report and
    config directories are created and verified writable, and
    ``PERFCATTLE_HOME`` / ``PERFCATTLE_REPORT_DIR`` / ``PERFCATTLE_CONFIG_DIR``
    are set so child processes and late imports agree with the chosen layout.
    Development runs without any override are a no-op that preserves the
    historical cwd/``~/.perfcattle`` behaviour.
    """
    active = uses_data_home()
    data = data_dir()
    report = report_dir()
    config = config_dir()
    if active:
        ensure_writable(data)
        ensure_writable(report)
        ensure_writable(config)
        os.environ[ENV_HOME] = str(data)
        os.environ[ENV_REPORT_DIR] = str(report)
        os.environ[ENV_CONFIG_DIR] = str(config)
        _align_caches(config)
    return {
        "active": active,
        "frozen": is_frozen(),
        "data_dir": str(data),
        "report_dir": str(report),
        "config_dir": str(config),
    }
