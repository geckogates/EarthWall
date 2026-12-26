"""
Advanced Graphics window (Graphics tab -> "Advanced Graphics…"): times the
alternative methods for each configurable step of the render pipeline on
THIS machine's hardware, and hosts every other performance-affecting
setting (anti-aliasing, projection, map set, zoom, clouds, stars,
atmosphere, globe view distance) in one place so their real cost can be
measured directly via a full-render timing.

The performance-affecting settings on the right are the *same* settings
as the ones in the main window's other tabs, not copies - this dialog is
handed the live settings dict, so a change here is visible in the main
window immediately (and vice versa, next time the dialog is reopened).

Timed pipeline steps (left column):
- Source resize filter (full map -> working size): lanczos / bicubic / bilinear
- Projection warp sampling: bilinear / nearest
- Supersample downscale filter: lanczos / bicubic / box
- Saved wallpaper format: png / jpeg / bmp

Also runs one full render at the current settings and reports where the
time in THAT render actually went, stage by stage (day/night compositing,
projection warp, clouds, hazard overlays, markers, ...) - including the
network fetch for earthquake/hurricane data (and, for storms, their
forecast track/cone/model "noodle" geometry) if those overlays are
enabled. That fetch is timed separately from the CPU pipeline stages
because it's latency to NOAA/USGS, not local compute, and can dominate
the total when it's stale and needs refreshing - the four generic step
timings above wouldn't show that at all.
"""
from __future__ import annotations

import os
import platform
import tempfile
import time

from PIL import Image
from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFormLayout, QGroupBox,
    QHBoxLayout, QLabel, QPushButton, QScrollArea, QSlider, QVBoxLayout,
    QWidget,
)
from PySide6.QtCore import Qt

from . import maps as maps_module
from . import projections as projections_module
from datetime import datetime

from .hazards import fetch_hazards
from .render import RESIZE_FILTERS, _load_maps, _parallel_resize, _render_map_image
from .sun import subsolar_point

# (settings key, title, [(method, hint), ...]) - description text lives in
# the combo's tooltip to keep each step to a single compact row.
STEPS = [
    ("resize_filter", "Source resize",
     "Shrinking the full map image to the working size.",
     [("lanczos", "best quality"), ("bicubic", "balanced"),
      ("bilinear", "fastest")]),
    ("warp_sampling", "Projection warp",
     "Sampling the map for globe/projection views (the heaviest step).",
     [("bilinear", "smooth"), ("nearest", "fastest, slightly blocky")]),
    ("downscale_filter", "Anti-aliasing downscale",
     "Shrinking the supersampled render back to screen size.",
     [("lanczos", "sharpest"), ("bicubic", "balanced"), ("box", "fast, soft")]),
    ("output_format", "Wallpaper file format",
     "Writing the finished wallpaper to disk.",
     [("png", "lossless, larger"), ("jpeg", "fast, small"),
      ("bmp", "fastest write, huge file")]),
]

TEST_W, TEST_H = 1920, 1080


# Internal pipeline-stage keys (set by _render_map_image's `timings=`
# kwarg, plus one added here for the post-render supersample downscale)
# mapped to the human-readable labels shown in the breakdown panel.
STAGE_LABELS = {
    "load_maps": "Load & resize source maps",
    "day_night_composite": "Day/night compositing",
    "recenter_sharpen": "Re-center + sharpen",
    "clouds": "Live cloud overlay",
    "star_field": "Star field background",
    "projection_warp": "Projection/globe warp",
    "atmosphere_glow": "Atmosphere glow",
    "hazards": "Hazard overlays (quakes/storms)",
    "city_markers": "City markers",
    "sky_markers": "Sun/Moon markers",
    "supersample_downscale": "Anti-aliasing downscale",
}


class BenchmarkWorker(QThread):
    progress = Signal(str)
    result = Signal(str, str, float)  # step key, method, seconds
    stage = Signal(str, float)  # pipeline stage key, seconds
    finished_all = Signal()
    failed = Signal(str)

    def __init__(self, settings: dict, cities: list[dict]):
        super().__init__()
        # A plain-value snapshot taken on the main thread at "Run
        # Benchmark" time - safe to read from this background thread even
        # if the user keeps tweaking the live settings dict afterwards.
        self.s = dict(settings)
        self.cities = cities

    def _time(self, fn, repeats: int = 2) -> float:
        best = float("inf")
        for _ in range(repeats):
            t0 = time.perf_counter()
            fn()
            best = min(best, time.perf_counter() - t0)
        return best

    def _current_projection(self):
        proj = projections_module.resolve(self.s.get("projection", "globe"))
        if proj.id == "globe_antipode":
            proj = projections_module.PROJECTIONS["globe"]
        if proj.id == "globe" and self.s.get("globe_view_distance_km"):
            proj = projections_module.Globe(self.s["globe_view_distance_km"])
        return proj

    def run(self) -> None:
        try:
            map_id = self.s.get("map_set", "blue_marble_july")
            self.progress.emit("Loading source map…")
            day, _night = _load_maps(map_id)

            self.progress.emit("Timing source resize filters…")
            for method, _ in STEPS[0][3]:
                f = RESIZE_FILTERS[method]
                secs = self._time(lambda: day.resize((3840, 1920), f), 1)
                self.result.emit("resize_filter", method, secs)

            self.progress.emit("Timing projection warp…")
            world = day.resize((3840, 1920), Image.BILINEAR)
            proj = self._current_projection()
            for method, _ in STEPS[1][3]:
                secs = self._time(lambda: projections_module.reproject(
                    world, proj, TEST_W, TEST_H, sampling=method))
                self.result.emit("warp_sampling", method, secs)

            self.progress.emit("Timing anti-aliasing downscale…")
            big = world.resize((3840, 2160), Image.BILINEAR)
            for method, _ in STEPS[2][3]:
                f = RESIZE_FILTERS[method]
                secs = self._time(lambda: big.resize((1920, 1080), f))
                self.result.emit("downscale_filter", method, secs)

            self.progress.emit("Timing output formats…")
            frame = big.resize((1920, 1080), Image.BILINEAR)
            for method, _ in STEPS[3][3]:
                suffix = {"png": ".png", "jpeg": ".jpg", "bmp": ".bmp"}[method]
                tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
                tmp.close()

                def save():
                    frame.save(tmp.name, quality=95)
                secs = self._time(save)
                os.unlink(tmp.name)
                self.result.emit("output_format", method, secs)

            self.progress.emit("Timing a full render at your current settings…")
            self._time_full_render()

            self.finished_all.emit()
        except Exception as e:  # noqa: BLE001
            self.failed.emit(str(e))

    def _time_full_render(self) -> None:
        s = self.s
        cloud_layer = None
        if s.get("live_clouds"):
            try:
                from . import clouds as clouds_module
                cloud_layer = clouds_module.get_cloud_layer(
                    source=s.get("cloud_source", "noaa"), cached_only=True)
            except Exception:  # noqa: BLE001 - quiet-failure like everywhere else
                cloud_layer = None

        # Fetch earthquakes/hurricanes (with per-storm track/cone/model
        # geometry) through the exact same code path the real render
        # worker uses, so the breakdown below can show whether *this* -
        # not any CPU pipeline stage - is what's actually slow. Timed on
        # its own: it's network-bound and its cost doesn't scale with
        # render resolution the way the CPU stages below do, so lumping
        # it into "full render" would be misleading either direction.
        self.progress.emit("Fetching hazard overlay data (earthquakes/storms)…")
        t0 = time.perf_counter()
        earthquakes, hurricanes = fetch_hazards(s)
        hazard_fetch_secs = time.perf_counter() - t0

        ss = max(1.0, float(s.get("supersampling", 1.0)))
        rw, rh = round(TEST_W * ss), round(TEST_H * ss)
        timings: dict[str, float] = {}

        def run_once():
            timings.clear()
            when = datetime.now().astimezone()
            sub_lat, sub_lon = subsolar_point(when)
            view = {
                "projection": s.get("projection", "globe"),
                "zoom": s.get("view_zoom", 1.0),
                "fill_screen": s.get("view_fill", False),
                "show_stars": s.get("show_stars", False),
                "atmosphere_glow": s.get("atmosphere_glow", False),
                "globe_view_distance_km": s.get("globe_view_distance_km", 0.0),
                "resize_filter": s.get("resize_filter", "lanczos"),
                "warp_sampling": s.get("warp_sampling", "bilinear"),
            }
            img = _render_map_image(
                rw, rh, self.cities, when, sub_lat, sub_lon,
                s.get("map_set", "blue_marble_july"),
                s.get("center_lon", 0.0), s.get("twilight_width_deg", 7.0),
                s.get("night_darkness", 0.85), cloud_layer,
                s.get("cloud_opacity", 0.35), s.get("cloud_density", 1.0),
                s.get("night_view", True), s.get("temp_units", "C"), None,
                earthquakes=earthquakes, hurricanes=hurricanes,
                hazard_style=s.get("hazard_style"),
                view=view, timings=timings)
            if ss > 1.0:
                f = RESIZE_FILTERS.get(s.get("downscale_filter", "lanczos"),
                                       Image.LANCZOS)
                t1 = time.perf_counter()
                _parallel_resize(img, (TEST_W, TEST_H), f)
                timings["supersample_downscale"] = time.perf_counter() - t1
        secs = self._time(run_once, repeats=1)
        self.result.emit("full_render", "current", secs)

        if hazard_fetch_secs > 0.001:
            self.stage.emit("hazard_network_fetch", hazard_fetch_secs)
        for label, stage_secs in timings.items():
            self.stage.emit(label, stage_secs)


class AdvancedGraphicsDialog(QDialog):
    """Run the pipeline benchmark, review timings, and adjust every
    performance-affecting setting from one compact, two-column window."""

    def __init__(self, parent, settings: dict, cities: list[dict],
                 sync_callback):
        super().__init__(parent)
        self.setWindowTitle("Advanced Graphics")
        self.resize(760, 560)
        self._settings = settings  # the live dict, not a copy
        self._cities = cities
        self._sync = sync_callback
        self._worker: BenchmarkWorker | None = None
        self._timings: dict[tuple[str, str], float] = {}
        self._stage_timings: dict[str, float] = {}
        self._step_combos: dict[str, QComboBox] = {}

        outer = QVBoxLayout(self)
        cpu = platform.processor() or platform.machine()
        intro = QLabel(
            f"Times each processing method on this machine "
            f"({cpu}, {os.cpu_count()} threads) at {TEST_W}x{TEST_H}. "
            f"Every control on the right is the same setting as in the "
            f"main window - changing it here changes it there too, and "
            f"lets you re-run the benchmark under different conditions "
            f"(map, projection, zoom, clouds…). \"Where the time actually "
            f"goes\" below breaks the full render down stage by stage, "
            f"including the network fetch for hazard overlays.")
        intro.setWordWrap(True)
        outer.addWidget(intro)

        columns = QHBoxLayout()
        columns.addWidget(self._build_steps_column(), stretch=1)
        columns.addWidget(self._build_settings_column(), stretch=1)
        outer.addLayout(columns, stretch=1)

        self.status = QLabel("Not run yet - click Run Benchmark.")
        self.status.setStyleSheet("color:#888;")
        outer.addWidget(self.status)

        btn_row = QHBoxLayout()
        self.run_btn = QPushButton("Run Benchmark")
        self.run_btn.clicked.connect(self._on_run)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        btn_row.addStretch()
        btn_row.addWidget(self.run_btn)
        btn_row.addWidget(close_btn)
        outer.addLayout(btn_row)

    # ------------------------------------------------------------- layout
    def _build_steps_column(self) -> QWidget:
        col = QWidget()
        layout = QVBoxLayout(col)
        layout.setContentsMargins(0, 0, 0, 0)

        full_box = QGroupBox("Full render (current settings)")
        full_form = QFormLayout(full_box)
        self.full_render_label = QLabel("Not measured yet")
        full_form.addRow("Time:", self.full_render_label)
        layout.addWidget(full_box)

        breakdown_box = QGroupBox("Where the time actually goes")
        breakdown_box.setToolTip(
            "Per-stage timing of the full render above, including the "
            "network fetch for earthquake/hurricane overlay data if "
            "those are enabled - which is often the real bottleneck "
            "(NOAA/USGS latency, not CPU) and wouldn't show up in a "
            "pixel-pipeline-only breakdown.")
        breakdown_layout = QVBoxLayout(breakdown_box)
        breakdown_layout.setContentsMargins(6, 4, 6, 4)
        self.breakdown_label = QLabel("Not measured yet.")
        self.breakdown_label.setWordWrap(True)
        self.breakdown_label.setStyleSheet("font-family: monospace;")
        self.breakdown_label.setTextFormat(Qt.PlainText)
        breakdown_layout.addWidget(self.breakdown_label)
        layout.addWidget(breakdown_box)

        for key, title, desc, methods in STEPS:
            box = QGroupBox(title)
            box.setToolTip(desc)
            form = QFormLayout(box)
            form.setContentsMargins(6, 4, 6, 4)
            combo = QComboBox()
            for method, quality in methods:
                combo.addItem(f"{method}  ({quality})", userData=method)
            combo.setToolTip(desc)
            idx = combo.findData(self._settings.get(key))
            combo.setCurrentIndex(max(0, idx))
            combo.currentIndexChanged.connect(
                lambda _i, k=key, c=combo: self._commit(k, c.currentData()))
            self._step_combos[key] = combo
            form.addRow("Method:", combo)
            layout.addWidget(box)

        layout.addStretch()
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setWidget(col)
        area.setFrameShape(QScrollArea.NoFrame)
        return area

    def _build_settings_column(self) -> QWidget:
        col = QWidget()
        layout = QVBoxLayout(col)
        layout.setContentsMargins(0, 0, 0, 0)

        box = QGroupBox("Performance-affecting settings")
        form = QFormLayout(box)
        form.setContentsMargins(6, 4, 6, 4)
        s = self._settings

        self.projection_combo = QComboBox()
        for pid, label in projections_module.display_choices():
            self.projection_combo.addItem(label, userData=pid)
        idx = self.projection_combo.findData(s.get("projection"))
        self.projection_combo.setCurrentIndex(max(0, idx))
        self.projection_combo.currentIndexChanged.connect(
            lambda: self._commit("projection", self.projection_combo.currentData()))
        form.addRow("Projection:", self.projection_combo)

        self.map_combo = QComboBox()
        for map_id, info in maps_module.list_map_sets().items():
            self.map_combo.addItem(info["name"], userData=map_id)
        idx = self.map_combo.findData(s.get("map_set"))
        self.map_combo.setCurrentIndex(max(0, idx))
        self.map_combo.currentIndexChanged.connect(
            lambda: self._commit("map_set", self.map_combo.currentData()))
        form.addRow("Map set:", self.map_combo)

        zoom_row = QHBoxLayout()
        self.zoom_slider = QSlider(Qt.Horizontal)
        self.zoom_slider.setRange(int(projections_module.ZOOM_MIN * 100),
                                  int(projections_module.ZOOM_MAX * 100))
        self.zoom_slider.setValue(int(s.get("view_zoom", 1.0) * 100))
        self.zoom_label = QLabel(f"{s.get('view_zoom', 1.0):.1f}x")
        self.zoom_label.setMinimumWidth(36)
        self.zoom_slider.valueChanged.connect(self._on_zoom_changed)
        zoom_row.addWidget(self.zoom_slider, stretch=1)
        zoom_row.addWidget(self.zoom_label)
        form.addRow("Zoom:", zoom_row)

        self.supersampling_combo = QComboBox()
        for label, factor in [("Off (fastest)", 1.0),
                               ("1.5x supersampling", 1.5),
                               ("2x supersampling (recommended)", 2.0),
                               ("3x supersampling (slow)", 3.0)]:
            self.supersampling_combo.addItem(label, userData=factor)
        self.supersampling_combo.setToolTip(
            "Anti-aliasing: the wallpaper is rendered this many times "
            "larger and scaled back down, which smooths jagged edges - "
            "the globe's rim, projection outlines, city markers. Previews "
            "always render fast at 1x regardless of this setting.")
        idx = self.supersampling_combo.findData(float(s.get("supersampling", 2.0)))
        self.supersampling_combo.setCurrentIndex(max(0, idx))
        self.supersampling_combo.currentIndexChanged.connect(
            lambda: self._commit("supersampling", self.supersampling_combo.currentData()))
        form.addRow("Anti-aliasing:", self.supersampling_combo)

        dist_row = QHBoxLayout()
        self.distance_combo = QComboBox()
        for label, km in projections_module.GLOBE_DISTANCE_PRESETS:
            self.distance_combo.addItem(label, userData=km)
        self.distance_spin = QDoubleSpinBox()
        self.distance_spin.setRange(1.0, 1_000_000_000.0)
        self.distance_spin.setDecimals(0)
        self.distance_spin.setSuffix(" km")
        dist_km = float(s.get("globe_view_distance_km", 0.0))
        idx = self.distance_combo.findData(dist_km)
        if idx >= 0:
            self.distance_combo.setCurrentIndex(idx)
            self.distance_spin.setValue(dist_km)
        else:
            self.distance_combo.setCurrentIndex(self.distance_combo.findData("custom"))
            self.distance_spin.setValue(dist_km)
        self.distance_spin.setEnabled(self.distance_combo.currentData() == "custom")
        self.distance_combo.currentIndexChanged.connect(self._on_distance_changed)
        self.distance_spin.valueChanged.connect(
            lambda v: self._commit("globe_view_distance_km", float(v)))
        dist_row.addWidget(self.distance_combo, stretch=1)
        dist_row.addWidget(self.distance_spin)
        form.addRow("Globe view distance:", dist_row)

        self.clouds_check = QCheckBox("Live clouds")
        self.clouds_check.setChecked(bool(s.get("live_clouds", False)))
        self.clouds_check.toggled.connect(
            lambda v: self._commit("live_clouds", v))
        form.addRow(self.clouds_check)

        self.stars_check = QCheckBox("Star field background")
        self.stars_check.setChecked(bool(s.get("show_stars", False)))
        self.stars_check.toggled.connect(
            lambda v: self._commit("show_stars", v))
        form.addRow(self.stars_check)

        self.atmosphere_check = QCheckBox("Globe atmosphere glow")
        self.atmosphere_check.setChecked(bool(s.get("atmosphere_glow", False)))
        self.atmosphere_check.toggled.connect(
            lambda v: self._commit("atmosphere_glow", v))
        form.addRow(self.atmosphere_check)

        layout.addWidget(box)
        layout.addStretch()
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setWidget(col)
        area.setFrameShape(QScrollArea.NoFrame)
        return area

    # ------------------------------------------------------------ syncing
    def _commit(self, key: str, value) -> None:
        """A duplicated setting changed in this window - write it straight
        into the (live, shared) settings dict and let the main window
        refresh its own widgets, save, and re-render."""
        self._settings[key] = value
        self._sync()

    def _on_zoom_changed(self, raw: int) -> None:
        self.zoom_label.setText(f"{raw / 100:.1f}x")
        self._commit("view_zoom", raw / 100)

    def _on_distance_changed(self, *_args) -> None:
        is_custom = self.distance_combo.currentData() == "custom"
        self.distance_spin.setEnabled(is_custom)
        value = self.distance_spin.value() if is_custom else self.distance_combo.currentData()
        self._commit("globe_view_distance_km", float(value))

    # ---------------------------------------------------------------- run
    def _on_run(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        self.run_btn.setEnabled(False)
        self._timings.clear()
        self._stage_timings: dict[str, float] = {}
        self.breakdown_label.setText("Running…")
        self._worker = BenchmarkWorker(self._settings, self._cities)
        self._worker.progress.connect(self.status.setText)
        self._worker.result.connect(self._on_result)
        self._worker.stage.connect(self._on_stage)
        self._worker.finished_all.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.finished.connect(lambda: setattr(self, "_worker", None))
        self._worker.start(QThread.LowestPriority)

    def _on_result(self, key: str, method: str, secs: float) -> None:
        if key == "full_render":
            self.full_render_label.setText(f"{secs * 1000:.0f} ms")
            return
        self._timings[(key, method)] = secs
        combo = self._step_combos[key]
        methods = dict(next(s[3] for s in STEPS if s[0] == key))
        idx = combo.findData(method)
        if idx >= 0:
            combo.setItemText(idx, f"{method}  ({methods[method]})  -  "
                                   f"{secs * 1000:.0f} ms")

    def _on_stage(self, label: str, secs: float) -> None:
        self._stage_timings[label] = secs

    def _on_finished(self) -> None:
        self.run_btn.setEnabled(True)
        for key, combo in self._step_combos.items():
            times = {m: t for (k, m), t in self._timings.items() if k == key}
            if not times:
                continue
            fastest = min(times, key=times.get)
            idx = combo.findData(fastest)
            if idx >= 0 and "fastest on this PC" not in combo.itemText(idx):
                combo.setItemText(idx, combo.itemText(idx) + "  ← fastest on this PC")
        self._render_breakdown()
        self.status.setText(
            "Done. Every method choice above is already applied.")

    def _render_breakdown(self) -> None:
        """Render self._stage_timings (populated by BenchmarkWorker.stage
        as the full render ran) as a sorted, human-readable list - the
        heaviest stage first - so it's obvious at a glance what to fix."""
        if not self._stage_timings:
            self.breakdown_label.setText(
                "No stage timing available (nothing was measurable, or "
                "this view skips every optional stage).")
            return
        total = sum(self._stage_timings.values())
        ranked = sorted(self._stage_timings.items(), key=lambda kv: -kv[1])
        name_w = max(len(STAGE_LABELS.get(k, k)) for k, _ in ranked)
        lines = []
        for key, secs in ranked:
            label = STAGE_LABELS.get(key, key)
            pct = (secs / total * 100.0) if total > 0 else 0.0
            flag = "  ← network fetch, not CPU" if key == "hazard_network_fetch" else ""
            lines.append(f"{label:<{name_w}}  {secs * 1000:7.0f} ms  "
                         f"({pct:4.1f}%){flag}")
        lines.append("")
        lines.append(f"{'total (stages measured)':<{name_w}}  {total * 1000:7.0f} ms")
        self.breakdown_label.setText("\n".join(lines))

    def _on_failed(self, message: str) -> None:
        self.run_btn.setEnabled(True)
        self.status.setText(f"Benchmark failed: {message}")
