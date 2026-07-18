"""
Maps-tab widget for fetching the extra built-in map imagery that isn't
shipped in the repo (seasonal NASA Blue Marble at 10800x5400, Black
Marble night lights, the stylized Solar System Scope map). Self-contained
(widget + its download worker) so the main window only adds it to a
layout and passes a completion callback.
"""
from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QGroupBox, QHBoxLayout, QLabel, QPushButton, QVBoxLayout,
)

from . import map_downloader


class MapDownloadWorker(QThread):
    """Fetches the built-in map imagery off the GUI thread."""
    progress = Signal(str)
    finished_ok = Signal()
    finished_err = Signal(str)

    def run(self) -> None:
        try:
            map_downloader.download_builtin_maps(
                progress=lambda msg: self.progress.emit(msg))
            self.finished_ok.emit()
        except Exception as e:  # noqa: BLE001
            self.finished_err.emit(str(e))


class MapDownloadBox(QGroupBox):
    """'Built-in map downloads' group box. `on_complete` runs after a
    successful download so the host can refresh its map list/preview."""

    def __init__(self, on_complete: Callable[[], None], parent=None):
        super().__init__("Built-in map downloads", parent)
        self._on_complete = on_complete
        self._worker: MapDownloadWorker | None = None

        layout = QVBoxLayout(self)
        note = QLabel(
            "Extra built-in imagery is downloaded once from its sources: "
            "NASA Blue Marble / Black Marble (public domain) and Solar "
            "System Scope (CC BY 4.0). Already-installed sets are skipped.")
        note.setWordWrap(True)
        note.setStyleSheet("color:#888;")
        layout.addWidget(note)

        row = QHBoxLayout()
        self.status_label = QLabel("")
        self.status_label.setStyleSheet("color:#888;")
        row.addWidget(self.status_label, stretch=1)
        self.download_btn = QPushButton(
            f"Download Built-in Maps (~{map_downloader.APPROX_TOTAL_MB} MB)")
        self.download_btn.clicked.connect(self._on_download)
        row.addWidget(self.download_btn)
        layout.addLayout(row)

        self.refresh_status()

    def refresh_status(self) -> None:
        missing = map_downloader.missing_sets()
        if not missing:
            self.status_label.setText("All built-in maps are installed.")
        else:
            self.status_label.setText(
                f"{len(missing)} built-in map set(s) not downloaded yet: "
                + ", ".join(missing))

    def _on_download(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        self.download_btn.setEnabled(False)
        self._worker = MapDownloadWorker()
        self._worker.progress.connect(self.status_label.setText)
        self._worker.finished_ok.connect(self._on_done)
        self._worker.finished_err.connect(self._on_failed)
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.finished.connect(
            lambda: setattr(self, "_worker", None))
        self._worker.start()

    def _on_done(self) -> None:
        from . import render as render_module
        render_module.invalidate_map_cache()
        self.download_btn.setEnabled(True)
        self.refresh_status()
        self._on_complete()

    def _on_failed(self, message: str) -> None:
        self.download_btn.setEnabled(True)
        self.status_label.setText(f"Download failed: {message}")
