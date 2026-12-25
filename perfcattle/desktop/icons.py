# -*- coding: utf-8 -*-
"""Vector icons for the desktop UI (inline SVGs, no external assets)."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

_ICON_PATHS = {
    "live": '<polyline points="3 12 7 12 10 5 14 19 17 12 21 12"/>',
    "reports": (
        '<path d="M8 3h6l4 4v12a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z"/>'
        '<path d="M14 3v4h4"/><path d="M10 12h6M10 16h6"/>'
    ),
    "analysis": (
        '<path d="M4 20V4"/><path d="M4 20h16"/>'
        '<path d="M7 15l4-5 3 3 5-7"/>'
    ),
    "compare": '<path d="M5 20V10"/><path d="M12 20V4"/><path d="M19 20v-7"/>',
    "settings": (
        '<circle cx="12" cy="12" r="3"/>'
        '<path d="M12 3v3M12 18v3M3 12h3M18 12h3M5.6 5.6l2.1 2.1M16.3 16.3l2.1 2.1'
        'M18.4 5.6l-2.1 2.1M7.7 16.3l-2.1 2.1"/>'
    ),
    "play": '<path d="M8 5l11 7-11 7z"/>',
    "stop": '<rect x="6" y="6" width="12" height="12" rx="2"/>',
    "refresh": (
        '<path d="M20 11a8 8 0 1 0-2.3 5.7"/><path d="M20 4v7h-7"/>'
    ),
    "search": '<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/>',
    "folder": (
        '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5'
        'a2 2 0 0 1-2-2z"/>'
    ),
    "export": (
        '<path d="M12 4v11"/><path d="M8 11l4 4 4-4"/><path d="M5 20h14"/>'
    ),
    "back": '<path d="M15 6l-6 6 6 6"/>',
    "launch": (
        '<path d="M14 4h6v6"/><path d="M20 4l-9 9"/>'
        '<path d="M10 5H6a2 2 0 0 0-2 2v11a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2v-3"/>'
    ),
    "devices": (
        '<rect x="7" y="3" width="10" height="18" rx="2"/><path d="M11 18h2"/>'
    ),
    "package": (
        '<path d="M3 8l9-5 9 5-9 5-9-5z"/><path d="M3 8v8l9 5 9-5V8"/>'
        '<path d="M12 13v8"/>'
    ),
    "process": (
        '<rect x="7" y="7" width="10" height="10" rx="2"/>'
        '<path d="M9 3v4M15 3v4M9 17v4M15 17v4M3 9h4M3 15h4M17 9h4M17 15h4"/>'
    ),
    "unity": (
        '<rect x="8" y="8" width="8" height="12" rx="4"/>'
        '<path d="M8 11H4M8 15H4M16 11h4M16 15h4M9 8l-2-3M15 8l2-3"/>'
    ),
    "gpu": (
        '<rect x="6" y="6" width="12" height="12" rx="2"/>'
        '<rect x="9" y="9" width="6" height="6"/>'
        '<path d="M9 3v3M15 3v3M9 18v3M15 18v3M3 9h3M3 15h3M18 9h3M18 15h3"/>'
    ),
    "log": (
        '<rect x="3" y="4" width="18" height="16" rx="2"/>'
        '<path d="M7 10l3 2.5L7 15M12 15h5"/>'
    ),
    "save": (
        '<path d="M5 4h11l3 3v13H5z"/><path d="M8 4v5h7V4M8 20v-6h8v6"/>'
    ),
    "trash": (
        '<path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13"/>'
    ),
    "check": '<path d="M5 12l5 5 9-10"/>',
    "monitor": (
        '<rect x="3" y="4" width="18" height="12" rx="2"/>'
        '<path d="M8 20h8M12 16v4"/>'
    ),
    "external": (
        '<path d="M14 4h6v6"/><path d="M20 4l-9 9"/>'
        '<path d="M10 5H5a1 1 0 0 0-1 1v13a1 1 0 0 0 1 1h13a1 1 0 0 0 1-1v-5"/>'
    ),
    "chevron-right": '<path d="M9 6l6 6-6 6"/>',
    "info": (
        '<circle cx="12" cy="12" r="9"/><path d="M12 10v7"/>'
        '<path d="M12 7h.01"/>'
    ),
}


def _svg_markup(name: str, color: str) -> str:
    body = _ICON_PATHS.get(name)
    if body is None:
        body = _ICON_PATHS["info"]
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
        'fill="none" stroke="{color}" stroke-width="1.8" '
        'stroke-linecap="round" stroke-linejoin="round">{body}</svg>'
    ).format(color=color, body=body)


@lru_cache(maxsize=256)
def pixmap(name: str, color: str = "#64748b", size: int = 18) -> QPixmap:
    """Render an inline SVG icon to a crisp HiDPI pixmap."""
    renderer = QSvgRenderer(QByteArray(_svg_markup(name, color).encode("utf-8")))
    pm = QPixmap(size * 2, size * 2)
    pm.fill(Qt.transparent)
    pm.setDevicePixelRatio(2.0)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.Antialiasing, True)
    renderer.render(painter, QRectF(0, 0, size, size))
    painter.end()
    return pm


@lru_cache(maxsize=128)
def icon(name: str, color: str = "#64748b", size: int = 18) -> QIcon:
    return QIcon(pixmap(name, color, size))


@lru_cache(maxsize=32)
def brand_logo(size: int = 32) -> QPixmap:
    """PerfCattle logo rendered from the bundled SVG (falls back silently)."""
    logo_path = (
        Path(__file__).resolve().parents[1] / "static" / "logo" / "logo.svg"
    )
    pm = QPixmap(size * 2, size * 2)
    pm.fill(Qt.transparent)
    pm.setDevicePixelRatio(2.0)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.Antialiasing, True)
    if logo_path.is_file():
        renderer = QSvgRenderer(str(logo_path))
        if renderer.isValid():
            renderer.render(painter, QRectF(0, 0, size, size))
    painter.end()
    return pm
