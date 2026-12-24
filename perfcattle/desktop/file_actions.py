"""Filesystem UI actions shared by desktop pages (no Flask imports)."""
from __future__ import annotations

import os

from logzero import logger
from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices


def resolve_folder(path):
    """Return an existing directory for ``path`` (file paths use their parent)."""
    if not path:
        return None
    absolute = os.path.abspath(os.path.expanduser(str(path)))
    if os.path.isfile(absolute):
        absolute = os.path.dirname(absolute)
    return absolute if os.path.isdir(absolute) else None


def open_in_file_manager(path, opener=None):
    """Reveal ``path`` in the OS file manager.

    ``opener`` receives the resolved folder path and is injectable so tests can
    verify the action without opening a window. Returns ``True`` when the
    opener accepted the request.
    """
    folder = resolve_folder(path)
    if not folder:
        return False
    if opener is None:
        opener = lambda target: QDesktopServices.openUrl(  # noqa: E731
            QUrl.fromLocalFile(target)
        )
    try:
        return bool(opener(folder))
    except Exception as exc:
        logger.warning("open folder failed: %s: %s", folder, exc)
        return False
