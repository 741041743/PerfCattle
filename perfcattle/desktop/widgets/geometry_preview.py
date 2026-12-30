"""Bounded, orthographic point preview of captured vertices only."""
import math

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QPainter, QPen
from PySide6.QtWidgets import QLabel


class GeometryPreview(QLabel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.points = []
        self.setTextFormat(Qt.PlainText)
        self.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.setWordWrap(True)
        self.setMinimumHeight(66)
        self.setContentsMargins(0, 0, 110, 0)

    def set_geometry(self, geometry):
        self.points = []
        geometry = geometry if isinstance(geometry, dict) else {}
        status = geometry.get('status') or '未采集'
        positions = geometry.get('positions')
        if status in ('complete', 'partial') and isinstance(positions, list):
            for point in positions[:4096]:
                if (isinstance(point, (list, tuple)) and len(point) == 3
                        and all(type(v) in (int, float) and -1e100 < v < 1e100 for v in point)):
                    self.points.append(tuple(point))
        parts = [f'几何: {status}', str(geometry.get('reason') or '')]
        if self.points:
            parts.append(f'XY 点云 ({len(self.points)} 点) · XYZ: {self.points[0]}')
        elif status in ('complete', 'partial'):
            parts.append('无有效顶点坐标')
        self.setText(' · '.join(filter(None, parts)))
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.points:
            return
        xs, ys, _ = zip(*self.points)
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        span = max(x1 - x0, y1 - y0)
        scale = min(96, self.height() - 8) / span if span else 1
        if not math.isfinite(scale):
            return
        painter = QPainter(self)
        painter.setPen(QPen(self.palette().highlight(), 3))
        for x, y, _ in self.points:
            painter.drawPoint(QPointF(self.width() - 54 + (x - (x0 + x1) / 2) * scale,
                                      self.height() / 2 - (y - (y0 + y1) / 2) * scale))
        painter.end()
