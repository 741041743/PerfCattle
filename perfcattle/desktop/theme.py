# -*- coding: utf-8 -*-
"""Desktop visual theme: design tokens, global QSS and small layout helpers.

Follows the original PerfCattle web UI (Tabler-inspired): light page background,
white rounded cards with subtle borders, blue primary actions, colour-coded
metric badges and a compact top navigation bar.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

COLORS = {
    "bg": "#f4f6fa",
    "surface": "#ffffff",
    "surface_alt": "#f8f9fb",
    "border": "#e5e9f0",
    "border_strong": "#d5dce6",
    "text": "#182433",
    "text_secondary": "#475467",
    "muted": "#667382",
    "subtle": "#8a94a6",
    "primary": "#206bc4",
    "primary_hover": "#1a5aa8",
    "primary_light": "#e8f1fc",
    "success": "#2fb344",
    "warning": "#f59f00",
    "danger": "#d63939",
    "purple": "#6f42c1",
    "pink": "#d63384",
    "teal": "#0ca678",
    "azure": "#4299e1",
    "orange": "#f76707",
    "cyan": "#17a2b8",
    "indigo": "#4263eb",
    "lime": "#74b816",
    "slate": "#64748b",
}

#: (badge glyph, accent colour) per live metric, mirroring the web cards.
METRIC_BADGES = {
    "cpu": ("CPU", "#206bc4"),
    "cpu_core": ("CORE", "#4263eb"),
    "memory": ("MEM", "#2fb344"),
    "memory_detail": ("MEM+", "#0ca678"),
    "fps": ("FPS", "#d63384"),
    "gpu": ("GPU", "#6f42c1"),
    "gpu_stats": ("GPU+", "#4299e1"),
    "network": ("NET", "#17a2b8"),
    "battery": ("BAT", "#f59f00"),
    "disk": ("DISK", "#64748b"),
    "file_io": ("IO", "#eab308"),
    "thermal": ("TMP", "#e03131"),
    "energy": ("PWR", "#74b816"),
}

_ASSET_DIR = (
    Path(__file__).resolve().parents[1] / "assets" / "desktop"
).as_posix()


def _asset(name: str) -> str:
    return "{}/{}".format(_ASSET_DIR, name)


def build_stylesheet() -> str:
    c = COLORS
    return """
* {{ outline: 0; }}
QMainWindow, QWidget#appRoot, QStackedWidget#pageStack,
QStackedWidget#reportsStack {{
    background: {bg};
}}
QWidget {{
    color: {text};
    font-size: 13px;
}}
QToolTip {{
    background: #1f2937;
    color: #ffffff;
    border: none;
    padding: 5px 8px;
    border-radius: 5px;
}}

/* ---------- shell ---------- */
QFrame#topBar {{
    background: {surface};
    border-bottom: 1px solid {border};
}}
QLabel[role="brand"] {{
    font-size: 20px;
    font-weight: bold;
    color: {text};
}}
QLabel[role="brandSub"] {{
    font-size: 10px;
    color: {subtle};
    letter-spacing: 1px;
}}
QListWidget#navigationList {{
    background: transparent;
    border: none;
    outline: 0;
}}
QListWidget#navigationList::item {{
    color: {text_secondary};
    padding: 7px 14px;
    margin: 0px 2px;
    border-radius: 8px;
    font-weight: normal;
}}
QListWidget#navigationList::item:hover {{
    background: #f1f4f9;
    color: {text};
}}
QListWidget#navigationList::item:selected {{
    background: {primary_light};
    color: {primary_hover};
    font-weight: bold;
}}

/* ---------- typography ---------- */
QLabel[role="pageTitle"] {{
    font-size: 23px;
    font-weight: bold;
    color: {text};
}}
QLabel[role="pageSubtitle"] {{
    font-size: 12px;
    color: {muted};
}}
QLabel[role="sectionTitle"] {{
    font-size: 15px;
    font-weight: bold;
    color: {text};
}}
QLabel[role="sectionSubtitle"] {{
    font-size: 12px;
    color: {subtle};
}}
QLabel[role="muted"] {{
    font-size: 12px;
    color: {muted};
}}
QLabel[role="fieldLabel"] {{
    font-size: 12px;
    color: {text_secondary};
}}
QLabel[role="pill"] {{
    background: #eef2f7;
    color: {text_secondary};
    border-radius: 10px;
    padding: 3px 10px;
    font-size: 11px;
}}
QLabel[role="statusPill"] {{
    background: #e9f7ed;
    color: #1f7a36;
    border-radius: 12px;
    padding: 4px 12px;
    font-size: 12px;
    font-weight: bold;
}}
QLabel[role="statusPill"][state="success"] {{
    background: #e9f7ed;
    color: #1f7a36;
}}
QLabel[role="statusPill"][state="busy"] {{
    background: {primary_light};
    color: {primary_hover};
}}
QLabel[role="statusPill"][state="error"] {{
    background: #fdeaea;
    color: #b42318;
}}
QLabel[role="statusPill"][state="idle"] {{
    background: #eef2f7;
    color: {text_secondary};
}}

/* ---------- cards ---------- */
QFrame[card="true"] {{
    background: {surface};
    border: 1px solid {border};
    border-radius: 10px;
}}
QFrame#metricCard {{
    background: {surface};
    border: 1px solid {border};
    border-radius: 10px;
}}
QFrame#metricCard:hover {{
    border-color: {border_strong};
}}

/* ---------- buttons ---------- */
QPushButton {{
    background: {surface};
    border: 1px solid {border_strong};
    border-radius: 6px;
    color: {text_secondary};
    padding: 6px 14px;
    min-height: 18px;
    font-weight: normal;
}}
QPushButton:hover {{
    background: #f8fafc;
    border-color: #b9c3d1;
    color: {text};
}}
QPushButton:pressed {{
    background: #eef2f7;
}}
QPushButton:disabled {{
    color: #a0aab8;
    background: #f5f7fa;
    border-color: {border};
}}
QPushButton[variant="primary"] {{
    background: {primary};
    border: 1px solid {primary};
    color: #ffffff;
    font-weight: bold;
}}
QPushButton[variant="primary"]:hover {{
    background: {primary_hover};
    border-color: {primary_hover};
}}
QPushButton[variant="primary"]:pressed {{
    background: #164b8c;
}}
QPushButton[variant="primary"]:disabled {{
    background: #a9c4e8;
    border-color: #a9c4e8;
    color: #ffffff;
}}
QPushButton[variant="danger"] {{
    background: {surface};
    border: 1px solid #e0a5a5;
    color: #c92a2a;
    font-weight: bold;
}}
QPushButton[variant="danger"]:hover {{
    background: #fff5f5;
    border-color: #d64545;
}}
QPushButton[variant="danger"]:disabled {{
    color: #d9b3b3;
    background: #faf7f7;
    border-color: #f0dddd;
}}
QPushButton[variant="ghost"] {{
    background: transparent;
    border: 1px solid transparent;
    color: {text_secondary};
    padding: 6px 10px;
}}
QPushButton[variant="ghost"]:hover {{
    background: #eef2f7;
    color: {text};
}}
QPushButton[variant="link"] {{
    background: transparent;
    border: none;
    color: {primary};
    padding: 3px 6px;
}}
QPushButton[variant="link"]:hover {{
    color: {primary_hover};
}}

/* ---------- inputs ---------- */
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background: {surface};
    border: 1px solid {border_strong};
    border-radius: 6px;
    padding: 6px 10px;
    min-height: 18px;
    color: {text};
    selection-background-color: #bcd4f2;
    selection-color: {text};
}}
QLineEdit:hover, QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover {{
    border-color: #b9c3d1;
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border: 1px solid {primary};
}}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled {{
    background: #f5f7fa;
    color: #a0aab8;
}}
QComboBox QLineEdit {{
    border: none;
    background: transparent;
    padding: 0px;
    margin: 0px;
    min-height: 16px;
}}
QComboBox QLineEdit:focus {{
    border: none;
}}
QComboBox::drop-down {{
    border: none;
    width: 26px;
}}
QComboBox::down-arrow {{
    image: url({chevron});
    width: 12px;
    height: 12px;
}}
QComboBox QAbstractItemView {{
    background: {surface};
    border: 1px solid {border_strong};
    border-radius: 8px;
    padding: 4px;
    selection-background-color: {primary_light};
    selection-color: {primary_hover};
    outline: 0;
}}
QComboBox QAbstractItemView::item {{
    min-height: 28px;
    padding: 4px 8px;
    border-radius: 5px;
}}
QComboBox QAbstractItemView::item:hover {{
    background: #f2f6fb;
}}
QComboBox QAbstractItemView::item:selected {{
    background: {primary_light};
    color: {primary_hover};
}}

/* ---------- checkboxes ---------- */
QCheckBox {{
    spacing: 8px;
    color: {text_secondary};
}}
QCheckBox::indicator {{
    width: 15px;
    height: 15px;
    border: 1px solid #c5cfdb;
    border-radius: 4px;
    background: {surface};
}}
QCheckBox::indicator:hover {{
    border-color: {primary};
}}
QCheckBox::indicator:checked {{
    background: {primary};
    border-color: {primary};
    image: url({check});
}}

/* ---------- tables / trees ---------- */
QTableWidget, QTableView, QTreeWidget, QListWidget#reportCaptureList {{
    background: {surface};
    alternate-background-color: #fafbfd;
    border: none;
    gridline-color: #eef1f6;
    selection-background-color: {primary_light};
    selection-color: {text};
    outline: 0;
}}
QTableWidget::item, QTreeWidget::item, QListView::item {{
    padding: 7px 10px;
    border-bottom: 1px solid #f1f4f8;
}}
QTableWidget::item:selected, QTreeWidget::item:selected, QListView::item:selected {{
    background: {primary_light};
    color: {text};
}}
QHeaderView::section {{
    background: {surface_alt};
    color: {muted};
    border: none;
    border-bottom: 1px solid {border};
    padding: 8px 10px;
    font-size: 12px;
    font-weight: bold;
}}
QTableCornerButton::section {{
    background: {surface_alt};
    border: none;
}}
QListWidget#reportCaptureList, QListWidget#compareReportList {{
    border: 1px solid {border};
    border-radius: 8px;
    padding: 4px;
}}
QListWidget#reportCaptureList::item, QListWidget#compareReportList::item {{
    border-bottom: none;
    border-radius: 6px;
    padding: 7px 10px;
}}
QListWidget#reportCaptureList::item:hover,
QListWidget#compareReportList::item:hover {{
    background: #f2f6fb;
}}
QListWidget#reportCaptureList::item:selected,
QListWidget#compareReportList::item:selected {{
    background: {primary_light};
    color: {primary_hover};
}}
QListWidget#compareReportList::indicator {{
    width: 15px;
    height: 15px;
    border: 1px solid #c5cfdb;
    border-radius: 4px;
    background: {surface};
}}
QListWidget#compareReportList::indicator:hover {{
    border-color: {primary};
}}
QListWidget#compareReportList::indicator:checked {{
    background: {primary};
    border-color: {primary};
    image: url({check});
}}

/* ---------- tabs ---------- */
QTabWidget::pane {{
    border: 1px solid {border};
    border-radius: 10px;
    background: {surface};
    top: -1px;
}}
QTabBar::tab {{
    background: transparent;
    color: {muted};
    padding: 8px 16px;
    margin-right: 6px;
    border: none;
    border-bottom: 2px solid transparent;
    font-weight: normal;
}}
QTabBar::tab:hover {{
    color: {text};
}}
QTabBar::tab:selected {{
    color: {primary};
    border-bottom: 2px solid {primary};
    font-weight: bold;
}}

/* ---------- group boxes ---------- */
QGroupBox {{
    background: {surface};
    border: 1px solid {border};
    border-radius: 10px;
    margin-top: 12px;
    padding: 14px 12px 10px 12px;
    font-weight: bold;
    color: {text};
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 12px;
    padding: 0px 6px;
    background: {surface};
    color: {text_secondary};
}}

/* ---------- scrollbars ---------- */
QScrollArea {{
    background: transparent;
    border: none;
}}
QScrollArea > QWidget > QWidget {{
    background: transparent;
}}
QScrollBar:vertical {{
    background: transparent;
    width: 10px;
    margin: 2px;
}}
QScrollBar::handle:vertical {{
    background: #cdd5e0;
    border-radius: 3px;
    min-height: 30px;
}}
QScrollBar::handle:vertical:hover {{
    background: #adb8c7;
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 10px;
    margin: 2px;
}}
QScrollBar::handle:horizontal {{
    background: #cdd5e0;
    border-radius: 3px;
    min-width: 30px;
}}
QScrollBar::handle:horizontal:hover {{
    background: #adb8c7;
}}
QScrollBar::add-line, QScrollBar::sub-line {{
    width: 0px;
    height: 0px;
}}
QScrollBar::add-page, QScrollBar::sub-page {{
    background: transparent;
}}

/* ---------- splitter / status bar ---------- */
QSplitter::handle {{
    background: transparent;
}}
QSplitter::handle:horizontal {{
    width: 10px;
}}
QSplitter::handle:vertical {{
    height: 10px;
}}
QStatusBar {{
    background: {surface};
    border-top: 1px solid {border};
    color: {muted};
    font-size: 12px;
}}
QStatusBar::item {{
    border: none;
}}

/* ---------- log panel ---------- */
QFrame#logCard {{
    background: {surface};
    border: 1px solid {border};
    border-radius: 10px;
}}
QLabel#logTitle {{
    font-size: 13px;
    font-weight: bold;
    color: {text_secondary};
}}
QPlainTextEdit#logText, QPlainTextEdit#logcatText {{
    background: #0f172a;
    color: #dbe4f0;
    border: none;
    border-radius: 8px;
    padding: 8px;
    selection-background-color: #334155;
    selection-color: #ffffff;
}}
QFrame#logcatCard {{
    background: {surface};
    border: 1px solid {border};
    border-radius: 10px;
}}
QLabel#logcatTitle {{
    font-size: 13px;
    font-weight: bold;
    color: {text_secondary};
}}
QLineEdit#logcatFilterEdit {{
    padding: 4px 8px;
    min-height: 16px;
}}

/* ---------- capture / report detail ---------- */
QLabel#captureStatus, QLabel#gpuCaptureStatus {{
    font-size: 14px;
    font-weight: bold;
    color: {text};
}}
QLabel#captureSummary, QLabel#gpuCaptureSummary {{
    background: {surface_alt};
    border: 1px solid {border};
    border-radius: 8px;
    padding: 10px 12px;
    color: {text_secondary};
    font-size: 12px;
}}
QLabel#captureNotes, QLabel#gpuCaptureNotes {{
    background: #fff8e6;
    border: 1px solid #f6e0a8;
    border-radius: 8px;
    padding: 8px 10px;
    color: #7a5b0c;
    font-size: 12px;
}}
QLabel#capturePreview, QLabel#gpuCaptureThumbnail {{
    background: #f8fafc;
    border: 1px dashed #d5dce6;
    border-radius: 8px;
    color: {subtle};
}}
QLabel#reportMetaLabel, QLabel#analysisMetaLabel, QLabel#analysisStatsLabel {{
    background: {surface_alt};
    border: 1px solid {border};
    border-radius: 8px;
    padding: 9px 12px;
    color: {text_secondary};
    font-size: 12px;
}}
QLabel#reportTitleLabel {{
    font-size: 20px;
    font-weight: bold;
    color: {text};
}}
QLabel#settingsReportDirLabel, QLabel#settingsSelectionLabel {{
    background: {surface_alt};
    border: 1px solid {border};
    border-radius: 8px;
    padding: 8px 12px;
    color: {text_secondary};
    font-size: 12px;
}}
QLabel#capturePreviewMeta {{
    color: {muted};
    font-size: 12px;
}}
QLabel#processStatusLabel {{
    color: {subtle};
    font-size: 12px;
}}
QLabel#reportEmptyState {{
    color: {subtle};
    font-size: 13px;
    line-height: 1.5;
}}
QFrame#unityTile {{
    background: {surface_alt};
    border: 1px solid {border};
    border-radius: 8px;
}}
QLabel#unityTileTitle {{
    color: {muted};
    font-size: 11px;
}}
QLabel#unityTileValue {{
    color: {text};
    font-size: 17px;
    font-weight: bold;
}}
QListWidget#unityCaptureList {{
    border: 1px solid {border};
    border-radius: 8px;
    padding: 4px;
}}
QListWidget#unityCaptureList::item {{
    border-bottom: none;
    border-radius: 6px;
    padding: 7px 10px;
}}
QListWidget#unityCaptureList::item:hover {{
    background: #f2f6fb;
}}
QListWidget#unityCaptureList::item:selected {{
    background: {primary_light};
    color: {primary_hover};
}}
QFrame#summaryTile {{
    background: {surface};
    border: 1px solid {border};
    border-radius: 10px;
}}
QLabel#summaryTileTitle {{
    color: {muted};
    font-size: 11px;
    font-weight: bold;
}}
QLabel#summaryStripEmpty {{
    color: {subtle};
    font-size: 12px;
    background: {surface};
    border: 1px dashed {border_strong};
    border-radius: 10px;
}}
QLabel#unityCaptureEmpty {{
    color: {subtle};
    font-size: 12px;
    padding: 8px 2px;
}}
""".format(**c, chevron=_asset("chevron-down.png"), check=_asset("check-white.png"))


def apply_theme(app) -> None:
    """Apply the Fusion style, palette and global stylesheet once per app."""
    if getattr(app, "_perfcattle_theme_applied", False):
        return
    app.setStyle("Fusion")

    palette = QPalette()
    palette.setColor(QPalette.Window, QColor(COLORS["bg"]))
    palette.setColor(QPalette.WindowText, QColor(COLORS["text"]))
    palette.setColor(QPalette.Base, QColor(COLORS["surface"]))
    palette.setColor(QPalette.AlternateBase, QColor(COLORS["surface_alt"]))
    palette.setColor(QPalette.Text, QColor(COLORS["text"]))
    palette.setColor(QPalette.Button, QColor(COLORS["surface"]))
    palette.setColor(QPalette.ButtonText, QColor(COLORS["text"]))
    palette.setColor(QPalette.Highlight, QColor(COLORS["primary"]))
    palette.setColor(QPalette.HighlightedText, QColor("#ffffff"))
    palette.setColor(QPalette.ToolTipBase, QColor("#1f2937"))
    palette.setColor(QPalette.ToolTipText, QColor("#ffffff"))
    palette.setColor(QPalette.PlaceholderText, QColor(COLORS["subtle"]))
    app.setPalette(palette)

    font = QFont()
    font.setFamilies(
        [
            "Microsoft YaHei UI",
            "Microsoft YaHei",
            "Segoe UI",
            "PingFang SC",
            "Noto Sans CJK SC",
            "Arial",
        ]
    )
    font.setPointSize(10)
    app.setFont(font)
    app.setStyleSheet(build_stylesheet())
    app._perfcattle_theme_applied = True


def polish(widget) -> None:
    """Re-apply the stylesheet after changing a dynamic property."""
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()


def set_variant(button, variant: str):
    button.setProperty("variant", variant)
    polish(button)
    return button


def set_status_pill(label, text: str, state: str = "idle"):
    from perfcattle.desktop import i18n

    label.setProperty("role", "statusPill")
    label.setProperty("state", state)
    label.setText(i18n.translate_text(str(text or "")))
    polish(label)
    return label


def status_state(text: str) -> str:
    """Classify a status message into an idle/busy/success/error pill state."""
    message = str(text or "")
    if any(word in message for word in ("失败", "错误", "找不到", "无法")):
        return "error"
    if (
        "正在" in message
        or "中…" in message
        or "采集中" in message
        or "抓帧中" in message
        or "等待" in message
    ):
        return "busy"
    if "未发现" not in message and any(
        word in message for word in ("已加载", "已保存", "已清空", "已启动", "已停止", "已导出", "已打开", "已对比", "发现 ", "完成")
    ):
        return "success"
    return "idle"


class Card(QFrame):
    """White rounded panel used as the primary visual container."""

    def __init__(self, parent=None, margins=(16, 14, 16, 14), spacing=10):
        super().__init__(parent)
        self.setProperty("card", True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(*margins)
        layout.setSpacing(spacing)


class PageHeader(QWidget):
    """Page title/subtitle block with a right-aligned action row."""

    def __init__(self, title: str, subtitle: str = "", parent=None):
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)
        self.title_label = QLabel(str(title), self)
        self.title_label.setProperty("role", "pageTitle")
        text_col.addWidget(self.title_label)
        self.subtitle_label = None
        if subtitle:
            self.subtitle_label = QLabel(str(subtitle), self)
            self.subtitle_label.setProperty("role", "pageSubtitle")
            text_col.addWidget(self.subtitle_label)
        row.addLayout(text_col)
        row.addStretch(1)
        self.actions = QHBoxLayout()
        self.actions.setContentsMargins(0, 0, 0, 0)
        self.actions.setSpacing(8)
        row.addLayout(self.actions)


def section_header(title: str, subtitle: str = "", right_widget=None, parent=None):
    """Compact heading row used inside cards."""
    widget = QWidget(parent)
    row = QHBoxLayout(widget)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(8)
    title_label = QLabel(str(title), widget)
    title_label.setProperty("role", "sectionTitle")
    row.addWidget(title_label)
    if subtitle:
        sub = QLabel(str(subtitle), widget)
        sub.setProperty("role", "sectionSubtitle")
        row.addWidget(sub)
    row.addStretch(1)
    if right_widget is not None:
        row.addWidget(right_widget)
    return widget


def hline(parent=None) -> QFrame:
    line = QFrame(parent)
    line.setFrameShape(QFrame.HLine)
    line.setFrameShadow(QFrame.Plain)
    line.setStyleSheet("background: {}; max-height: 1px; border: none;".format(
        COLORS["border"]
    ))
    line.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    return line
