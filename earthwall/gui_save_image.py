"""The "Save Image" button: what the wallpaper shows now, as a 4K or 8K
picture, with or without everything that is drawn on top of the Earth."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QStandardPaths
from PySide6.QtWidgets import QFileDialog, QMenu, QPushButton

from .gui_worker import RenderWorker
from .render import _RESIZED_CACHE

SIZES = (("4K", 3840), ("8K", 7680))  # the longest side


def size_for(longest: int, width: int, height: int) -> tuple[int, int]:
    """That size in the shape of the wallpaper."""
    scale = longest / max(1, width, height)
    return max(1, round(width * scale)), max(1, round(height * scale))


class SaveImageButton(QPushButton):
    """Put in the window's row of buttons. `window` is the MainWindow."""

    def __init__(self, window):
        super().__init__("Save Image")
        self._window = window
        self._worker: RenderWorker | None = None
        self._folder = ""
        self.setToolTip(
            "Save what the wallpaper shows now as a picture. Labels are the "
            "cities, storms, earthquakes and the sun and moon markers.")
        menu = QMenu(self)
        for name, longest in SIZES:
            for labels in (True, False):
                menu.addAction(
                    f"{name}, {'with' if labels else 'without'} labels...",
                    # (*_a: Qt may pass a "checked" along.)
                    lambda *_a, n=name, s=longest, on=labels: self._ask(n, s, on))
        self.setMenu(menu)

    def _ask(self, name: str, longest: int, labels: bool) -> None:
        folder = self._folder or QStandardPaths.writableLocation(
            QStandardPaths.PicturesLocation) or str(Path.home())
        start = Path(folder) / f"Earth {datetime.now():%Y-%m-%d %H.%M} {name}.png"
        path, _ = QFileDialog.getSaveFileName(
            self._window, "Save Image", str(start),
            "PNG, exact (*.png);;JPEG, much smaller (*.jpg)")
        if path:
            self.save(path, longest, labels)

    def save(self, path: str, longest: int, labels: bool) -> None:
        if self._worker is not None:
            return
        window, target = self._window, Path(path)
        kind = {".jpg": "jpeg", ".jpeg": "jpeg"}.get(target.suffix.lower(), "png")
        if kind == "png" and target.suffix.lower() != ".png":
            target = target.with_name(target.name + ".png")
        self._folder = str(target.parent)
        settings = dict(
            window.settings, output_format=kind, low_usage_mode=False,
            resize_filter="lanczos", warp_sampling="bilinear")
        if longest > 4000:
            settings["supersampling"] = 1.0  # fine enough; 16K takes gigabytes
        width, height = size_for(longest, *window._current_resolution())
        self._kept = set(_RESIZED_CACHE)
        self._worker = RenderWorker(
            settings, list(window.cities), str(target), width, height,
            apply_wallpaper=False, monitor_layout=window._render_layout(),
            data_refresher=window.refresher_for_renders(),
            one_off=True, labels=labels)
        self._worker.finished_ok.connect(self._saved)
        self._worker.finished_err.connect(self._failed)
        self._worker.finished.connect(self._done)
        self.setEnabled(False)
        self.setText("Saving...")
        self._worker.start(RenderWorker.Priority.LowPriority)

    def _saved(self, path: str) -> None:
        self._window.status_label.setText(f"Saved {path}")

    def _failed(self, error: str) -> None:
        self._window.status_label.setText(f"Couldn't save the image: {error}")

    def _done(self) -> None:
        self._worker.deleteLater()
        self._worker = None
        # Maps resized for the big picture aren't needed again.
        for key in set(_RESIZED_CACHE) - self._kept:
            _RESIZED_CACHE.pop(key, None)
        self.setEnabled(True)
        self.setText("Save Image")

    def shutdown(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.wait(15000)
