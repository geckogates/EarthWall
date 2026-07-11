"""
A small interactive flat-map widget for picking the view center: shows the
current map set as an equirectangular thumbnail with a pin at the chosen
(longitude, latitude); clicking (or dragging) moves the pin and emits the
new coordinates. Clicking the top edge means "look down from above the
North Pole", the middle row is the equator, and so on - the same
coordinates every projection's oblique view is built from.
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QRect, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QSizePolicy, QWidget


class MapPickWidget(QWidget):
    picked = Signal(float, float)  # (lon_deg, lat_deg)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pixmap: QPixmap | None = None
        self._lon = 0.0
        self._lat = 0.0
        self.setMinimumSize(320, 160)
        self.setMaximumHeight(240)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.setCursor(Qt.CrossCursor)
        self.setToolTip("Click anywhere to center the view over that spot.")

    # ------------------------------------------------------------- state
    def set_map_image(self, path) -> None:
        pixmap = QPixmap(str(path))
        if pixmap.isNull():
            self._pixmap = None
        else:
            # Thumbnail once at load: the sources can be 10800x5400, far
            # too heavy to keep around and rescale on every paint.
            self._pixmap = pixmap.scaledToWidth(960, Qt.SmoothTransformation)
        self.update()

    def set_center(self, lon: float, lat: float) -> None:
        self._lon = float(lon)
        self._lat = float(lat)
        self.update()

    # ---------------------------------------------------------- geometry
    def _map_rect(self) -> QRect:
        """Largest 2:1 rectangle that fits, centered - the drawable map
        area, which is also the click coordinate space."""
        w, h = self.width(), self.height()
        map_w = min(w, h * 2)
        map_h = map_w // 2
        return QRect((w - map_w) // 2, (h - map_h) // 2, map_w, map_h)

    def _pos_to_lonlat(self, pos) -> tuple[float, float] | None:
        r = self._map_rect()
        if r.width() <= 0 or r.height() <= 0:
            return None
        fx = (pos.x() - r.x()) / r.width()
        fy = (pos.y() - r.y()) / r.height()
        fx = min(1.0, max(0.0, fx))
        fy = min(1.0, max(0.0, fy))
        return fx * 360.0 - 180.0, 90.0 - fy * 180.0

    # ------------------------------------------------------------ events
    def mousePressEvent(self, event) -> None:
        self._pick(event.position())

    def mouseMoveEvent(self, event) -> None:
        if event.buttons() & Qt.LeftButton:
            self._pick(event.position())

    def _pick(self, posf) -> None:
        result = self._pos_to_lonlat(posf.toPoint())
        if result is None:
            return
        self._lon, self._lat = result
        self.update()
        self.picked.emit(self._lon, self._lat)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor(12, 12, 16))

        r = self._map_rect()
        if self._pixmap is not None:
            painter.drawPixmap(r, self._pixmap)
        else:
            painter.setPen(QColor(140, 140, 140))
            painter.drawText(self.rect(), Qt.AlignCenter, "No map image")

        if not self.isEnabled():
            painter.fillRect(r, QColor(20, 20, 25, 150))
            return

        # Pin: full-width/height crosshair plus a ringed dot, so the
        # chosen latitude and longitude read as lines on the map too.
        x = r.x() + (self._lon + 180.0) / 360.0 * r.width()
        y = r.y() + (90.0 - self._lat) / 180.0 * r.height()

        crosshair = QPen(QColor(255, 255, 255, 90), 1, Qt.DashLine)
        painter.setPen(crosshair)
        painter.drawLine(int(x), r.top(), int(x), r.bottom())
        painter.drawLine(r.left(), int(y), r.right(), int(y))

        painter.setPen(QPen(QColor(20, 20, 20, 230), 2))
        painter.setBrush(QColor(255, 90, 60, 235))
        painter.drawEllipse(int(x) - 5, int(y) - 5, 10, 10)
        painter.setBrush(QColor(255, 255, 255, 255))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(int(x) - 1, int(y) - 1, 3, 3)
