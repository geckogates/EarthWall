"""
A small diagram of the physical monitor layout (positions and sizes in
desktop coordinates, as reported by monitors.enumerate_monitors), used by
the Monitors tab: each monitor is drawn as a numbered rectangle, and in
per-monitor mode clicking one selects which monitor's view is being
edited. Monitors with a custom view get a small accent badge.
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QRectF, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget


class MonitorLayoutWidget(QWidget):
    monitor_selected = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._monitors: list[dict] = []
        self._selected = 0
        self._customized: set[int] = set()
        self._selectable = False
        self.setMinimumHeight(110)
        self.setMaximumHeight(170)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

    def set_monitors(self, monitors: list[dict]) -> None:
        self._monitors = sorted(monitors, key=lambda m: (m["x"], m["y"]))
        self._selected = min(self._selected, max(0, len(self._monitors) - 1))
        self.update()

    def set_selected(self, index: int) -> None:
        self._selected = index
        self.update()

    def set_customized(self, indices: set[int]) -> None:
        self._customized = set(indices)
        self.update()

    def set_selectable(self, selectable: bool) -> None:
        self._selectable = selectable
        self.setCursor(Qt.PointingHandCursor if selectable else Qt.ArrowCursor)
        self.update()

    # ---------------------------------------------------------- geometry
    def _rects(self) -> list[QRectF]:
        if not self._monitors:
            return []
        x0 = min(m["x"] for m in self._monitors)
        y0 = min(m["y"] for m in self._monitors)
        x1 = max(m["x"] + m["width"] for m in self._monitors)
        y1 = max(m["y"] + m["height"] for m in self._monitors)
        vw, vh = max(1, x1 - x0), max(1, y1 - y0)
        margin = 10
        scale = min((self.width() - 2 * margin) / vw,
                    (self.height() - 2 * margin) / vh)
        ox = (self.width() - vw * scale) / 2
        oy = (self.height() - vh * scale) / 2
        return [QRectF(ox + (m["x"] - x0) * scale, oy + (m["y"] - y0) * scale,
                       m["width"] * scale, m["height"] * scale)
                for m in self._monitors]

    def mousePressEvent(self, event) -> None:
        if not self._selectable:
            return
        pos = event.position()
        for i, rect in enumerate(self._rects()):
            if rect.contains(pos):
                self._selected = i
                self.update()
                self.monitor_selected.emit(i)
                return

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor(14, 14, 18))

        if not self._monitors:
            painter.setPen(QColor(150, 150, 150))
            painter.drawText(self.rect(), Qt.AlignCenter, "No monitors detected")
            return

        font = QFont(self.font())
        for i, rect in enumerate(self._rects()):
            mon = self._monitors[i]
            selected = self._selectable and i == self._selected
            body = QColor(55, 90, 140) if selected else QColor(40, 44, 52)
            painter.setBrush(body)
            painter.setPen(QPen(QColor(120, 180, 255) if selected
                                else QColor(105, 110, 120), 2))
            painter.drawRoundedRect(rect.adjusted(2, 2, -2, -2), 4, 4)

            if i in self._customized:
                painter.setBrush(QColor(255, 170, 40))
                painter.setPen(Qt.NoPen)
                painter.drawEllipse(rect.topRight().x() - 14,
                                    rect.topRight().y() + 6, 8, 8)
                painter.setPen(QPen(QColor(105, 110, 120), 2))

            painter.setPen(QColor(235, 235, 240) if selected
                           else QColor(190, 190, 200))
            font.setPointSizeF(max(8.0, rect.height() / 7))
            font.setBold(True)
            painter.setFont(font)
            label = f"{i + 1}"
            if mon.get("primary"):
                label += " ★"
            painter.drawText(rect, Qt.AlignHCenter | Qt.AlignVCenter,
                             f"{label}\n{mon['width']}x{mon['height']}")
