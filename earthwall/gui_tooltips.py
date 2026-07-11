"""
App-wide tooltip behavior: hovering a control for a couple of seconds
shows its explanation, which stays up long enough to actually read - the
display time scales with the tip's length ((word count + 5) seconds) -
and disappears as soon as the mouse moves.

Installed as a global event filter: it intercepts Qt's ToolTip events
(suppressing the default quick-flash tooltip) and re-shows them on its
own schedule, so every widget that sets `setToolTip()` gets the behavior
for free.
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPoint, QTimer
from PySide6.QtWidgets import QToolTip, QWidget

HOVER_DELAY_MS = 2000  # hover this long before the tip appears
EXTRA_SECONDS = 5      # display time = word count + this many seconds


class FriendlyToolTips(QObject):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._pending: tuple[QWidget, QPoint, str] | None = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._show_pending)

    def eventFilter(self, obj, event) -> bool:
        etype = event.type()
        if etype == QEvent.ToolTip and isinstance(obj, QWidget):
            text = obj.toolTip()
            if text:
                # Swallow the default tooltip and arm our delayed one.
                self._pending = (obj, event.globalPos(), text)
                self._timer.start(HOVER_DELAY_MS)
                return True
            return False

        # Any interaction cancels a pending tip; a visible one is hidden
        # by Qt itself on mouse movement.
        if etype in (QEvent.MouseMove, QEvent.MouseButtonPress,
                     QEvent.Leave, QEvent.Wheel, QEvent.KeyPress,
                     QEvent.WindowDeactivate):
            if self._timer.isActive():
                self._timer.stop()
                self._pending = None
        return False

    def _show_pending(self) -> None:
        if self._pending is None:
            return
        widget, pos, text = self._pending
        self._pending = None
        try:
            if not widget.isVisible() or not widget.underMouse():
                return
        except RuntimeError:  # widget deleted while we waited
            return
        duration_ms = (len(text.split()) + EXTRA_SECONDS) * 1000
        QToolTip.showText(pos, text, widget, widget.rect(), duration_ms)
