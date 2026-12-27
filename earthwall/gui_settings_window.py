"""
The fork's reorganized settings window.

SettingsWindow subclasses upstream's MainWindow and lets it build ALL of
its widgets first (super()._build_ui()), then re-houses them into a
6-tab layout:

    General        - upstream's General page + fork render scheduling,
                     the Advanced Graphics dialog, and the UI-layout
                     switch (this window vs upstream's original).
    Maps & Layers  - a compact map picker (full list in a Manage Maps
                     popup, incl. the built-in imagery downloader) and a
                     quick Layers list: Day/Night, Clouds, Hazards, City
                     weather, Sky, Moon - each row a toggle + live status
                     + an Advanced popup holding the detailed controls.
    Projection     - the fork's projection/zoom/fill/globe-distance tab.
    Location       - view-center tracking + click-to-pick map, and city
                     management (summary + Manage Cities popup hosting
                     upstream's full cities page).
    Display        - upstream's Map View & Display page unchanged.
    Remote         - views for phones and other devices (remote.py).

Because every upstream widget is created by upstream's own builders and
merely re-parented, upstream's _load_settings_into_ui /
_on_settings_changed / hazard-style / profile / city logic all keep
working without modification - gui_main_window.py itself stays pristine
(pick the "classic" UI layout to see it exactly as upstream ships it).
"""
from __future__ import annotations

import math

from PySide6.QtCore import Qt, QThread, QTimer
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QGroupBox,
    QGridLayout, QHBoxLayout, QLabel, QPushButton, QScrollArea,
    QTabWidget, QVBoxLayout, QWidget,
)

from . import clouds as clouds_module
from . import hazards as hazards_module
from . import maps as maps_module
from . import projections as projections_module
from . import realview
from . import settings as settings_module
from .gui_main_window import MainWindow, WALLPAPER_BASE, PREVIEW_OUTPUT, \
    PREVIEW_DEBOUNCE_MS
from .gui_map_download import MapDownloadBox
from .gui_power import DisplayPowerWatcher
from .gui_remote_tab import RemoteTab
from .gui_view_tabs import (
    CloudExtrasPanel, HazardExtrasPanel, LocationPanel, MoonPanel,
    NightExtrasPanel, PerformancePanel, ProjectionTab, SkyPanel,
)
from .gui_worker import RenderWorker
from .wallpaper import pick_next_wallpaper_path


def _take_group_box(page: QWidget, title: str) -> QGroupBox:
    """Detach and return the QGroupBox with the given title from a page
    built by one of upstream's tab builders."""
    layout = page.layout()
    for i in range(layout.count()):
        w = layout.itemAt(i).widget()
        if isinstance(w, QGroupBox) and w.title() == title:
            layout.removeWidget(w)
            w.setParent(None)
            return w
    raise LookupError(f"group box {title!r} not found")


def _fit_view_to_points(projection_id: str, lonlat_points: list,
                        aspect_w: float, aspect_h: float,
                        globe_view_distance_km: float = 0.0,
                        straight_equator: bool = False) -> tuple[float, float, float]:
    """Compute (center_lon, center_lat, zoom) that frames every given
    (lon, lat) point within an `aspect_w` x `aspect_h` canvas for the
    given projection - used to center the storm-tracking view on a
    storm's full track/cone/noodle extent instead of just its current
    position. Reuses the exact projection math render.py's warp uses
    (proj.forward, ObliqueAspect) so the fit is accurate for whichever
    projection the user currently has selected, including oblique/globe
    tilts. Falls back to (first point, zoom 1.0) if nothing projects."""
    lons = [p[0] for p in lonlat_points]
    lats = [p[1] for p in lonlat_points]
    # Antimeridian-aware average: unwrap every longitude relative to the
    # first point (the storm's own current position) before averaging,
    # so a track crossing 180 doesn't average out to the wrong side.
    base = lons[0]
    unwrapped = [((lon - base + 180) % 360) - 180 + base for lon in lons]
    center_lon = ((sum(unwrapped) / len(unwrapped) + 180) % 360) - 180
    center_lat = max(-85.0, min(85.0, sum(lats) / len(lats)))

    proj = projections_module.resolve(projection_id)
    if proj.id == "globe" and globe_view_distance_km:
        proj = projections_module.Globe(globe_view_distance_km)

    pan_y = 0.0
    if center_lat != 0.0:
        if straight_equator:
            result = proj.forward(0.0, math.radians(center_lat))
            if result is not None:
                pan_y = max(-proj.half_h, min(proj.half_h, result[1]))
        else:
            proj = projections_module.ObliqueAspect(proj, center_lat)

    max_x = max_y = 0.0
    visible = 0
    for lon, lat in lonlat_points:
        rel_lon = ((lon - center_lon + 180) % 360) - 180
        result = proj.forward(math.radians(rel_lon), math.radians(lat))
        if result is None:
            continue  # far side of a globe view - ignore for fitting
        x, y = result
        y -= pan_y
        max_x = max(max_x, abs(x))
        max_y = max(max_y, abs(y))
        visible += 1

    if visible == 0 or (max_x == 0.0 and max_y == 0.0):
        return center_lon, center_lat, 1.0

    padding = 1.35  # headroom so the track doesn't touch the frame edges
    scale_x = (aspect_w / 2) / (max_x * padding) if max_x > 0 else float("inf")
    scale_y = (aspect_h / 2) / (max_y * padding) if max_y > 0 else float("inf")
    scale_needed = min(scale_x, scale_y)
    base_scale = min(aspect_w / (2 * proj.half_w), aspect_h / (2 * proj.half_h))
    zoom = scale_needed / base_scale
    zoom = max(projections_module.ZOOM_MIN, min(projections_module.ZOOM_MAX, zoom))
    return center_lon, center_lat, zoom


def _take_widget(widget: QWidget) -> QWidget:
    """Detach a specific widget from whatever layout currently owns it."""
    parent = widget.parentWidget()
    if parent is not None and parent.layout() is not None:
        parent.layout().removeWidget(widget)
    widget.setParent(None)
    return widget


class SettingsWindow(MainWindow):
    def __init__(self):
        # Storm-tracking state (see track_storm/stop_tracking) - set
        # before _build_ui() runs, since building the Hazards panel reads
        # it to initialise the tracking checkbox's display.
        self._tracked_storm_id: str | None = None
        self._pre_track_snapshot: dict | None = None

        super().__init__()
        # Display power watcher (Windows): lets auto-updates skip while
        # the monitor sleeps and catch up the moment it wakes. Inert on
        # other platforms (display_on stays True).
        self._update_pending = False
        self._power_watcher = DisplayPowerWatcher(self)
        try:
            self._power_watcher.register(int(self.winId()))
        except Exception:
            pass
        self._power_watcher.display_changed.connect(self._on_display_power)

    # ------------------------------------------------------------ layout
    def _build_ui(self) -> None:
        # Let upstream build the preview pane and every widget with its
        # normal wiring, then reorganize the tabs.
        super()._build_ui()

        tabs = self.centralWidget().findChild(QTabWidget)
        pages = []
        while tabs.count():
            area = tabs.widget(0)
            page = area.takeWidget() if isinstance(area, QScrollArea) else area
            pages.append(page)
            tabs.removeTab(0)
            if isinstance(area, QScrollArea):
                area.deleteLater()
        general_page, maps_page, clouds_page, displays_page, cities_page = pages

        # ---- Pull the sections we re-house out of upstream's pages ----
        clouds_box = _take_group_box(clouds_page, "Live clouds")
        night_side_box = _take_group_box(clouds_page, "Night side")
        temp_box = _take_group_box(clouds_page, "City weather display")
        hazards_box = _take_group_box(clouds_page, "Natural hazards (live data)")
        twilight_box = _take_group_box(maps_page, "Day/night edge softness")
        darkness_box = _take_group_box(maps_page, "Night side darkness")
        clouds_page.deleteLater()  # empty shell now

        # A few of upstream's checkbox labels are long enough to force a
        # horizontal scrollbar at our window width; shorten them and keep
        # the original wording as the tooltip. (Text-only changes on the
        # widgets - upstream's builder code is untouched.)
        for check, text in [
            (self.start_in_tray_check, "Start hidden in the system tray"),
            (self.low_usage_check, "Low usage mode (~30-50% less CPU)"),
            (self.pause_on_fullscreen_check,
             "Pause updates while a fullscreen app is active"),
        ]:
            if not check.toolTip():
                check.setToolTip(check.text())
            check.setText(text)
        if hasattr(self, "tile_map_check"):
            if not self.tile_map_check.toolTip():
                self.tile_map_check.setToolTip(self.tile_map_check.text())
            self.tile_map_check.setText(
                "Tile the map horizontally (fills ultrawide gaps)")

        # Layer-row toggles come out of their boxes; the boxes' remaining
        # detail controls become the Advanced popups. Row labels are
        # shortened - the original wording moves to tooltips.
        _take_widget(self.night_view_check)
        self.night_view_check.setToolTip(self.night_view_check.text())
        self.night_view_check.setText("Day && night")
        night_side_box.deleteLater()
        _take_widget(self.clouds_check)
        self.clouds_check.setToolTip(
            "Overlay near-real-time cloud cover (needs internet)")
        self.clouds_check.setText("Live clouds")
        _take_widget(self.hurricanes_check)
        self.hurricanes_check.setToolTip(self.hurricanes_check.text())
        self.hurricanes_check.setText("Hurricanes")
        _take_widget(self.earthquakes_check)
        self.earthquakes_check.setToolTip(self.earthquakes_check.text())
        self.earthquakes_check.setText("Earthquakes")

        # ---- Fork panels ----------------------------------------------
        self.projection_tab = ProjectionTab(self.settings, self._fork_changed)
        self.location_panel = LocationPanel(self.settings, self._fork_changed)
        self.sky_panel = SkyPanel(self.settings, self._fork_changed)
        self.moon_panel = MoonPanel(self.settings, self._fork_changed)
        self.night_extras_panel = NightExtrasPanel(self.settings, self._fork_changed)
        self.cloud_extras_panel = CloudExtrasPanel(self.settings, self._fork_changed)
        self.hazard_extras_panel = HazardExtrasPanel(
            self.settings, self._fork_changed, self.stop_tracking)
        self.performance_panel = PerformancePanel(self.settings, self._fork_changed)

        # ---- Advanced popup dialogs -----------------------------------
        self._daynight_dialog = self._make_dialog(
            "Day & Night - Advanced", twilight_box, darkness_box,
            self.night_extras_panel)
        self._clouds_dialog = self._make_dialog(
            "Clouds - Advanced", clouds_box, self.cloud_extras_panel)
        self._hazards_dialog = self._make_dialog(
            "Hazards - Advanced", hazards_box, self.hazard_extras_panel)
        self._weather_dialog = self._make_dialog(
            "City weather - Advanced", temp_box)
        self._sky_dialog = self._make_dialog(
            "Sky - Advanced", self.sky_panel)
        self._moon_dialog = self._make_dialog(
            "Moon - Advanced", self.moon_panel)

        # Manage Maps: upstream's map list/import/delete page plus the
        # fork's built-in imagery downloader.
        self.map_download_box = MapDownloadBox(self._on_fork_maps_downloaded)
        maps_page.layout().insertWidget(
            maps_page.layout().count(), self.map_download_box)
        self._maps_dialog = self._make_dialog("Manage Maps", maps_page)

        # Manage Cities: upstream's full cities page.
        self._cities_dialog = self._make_dialog("Manage Cities", cities_page)

        # ---- General tab: upstream page + fork extras -----------------
        gen_layout = general_page.layout()
        insert_at = max(0, gen_layout.count() - 1)  # before the stretch

        graphics_box = QGroupBox("Graphics quality")
        graphics_row = QHBoxLayout(graphics_box)
        graphics_label = QLabel(
            "Anti-aliasing (supersampling), per-step processing methods, "
            "output format, and a pipeline benchmark:")
        graphics_label.setWordWrap(True)
        graphics_label.setStyleSheet("color:#888;")
        graphics_row.addWidget(graphics_label, stretch=1)
        graphics_btn = QPushButton("Advanced Graphics…")
        graphics_btn.clicked.connect(self._open_advanced_graphics)
        graphics_row.addWidget(graphics_btn)

        ui_box = QGroupBox("Settings window layout")
        ui_row = QHBoxLayout(ui_box)
        ui_row.addWidget(QLabel("Layout:"))
        self.ui_layout_combo = QComboBox()
        self.ui_layout_combo.addItem("EarthWall fork (reorganized tabs)", "fork")
        self.ui_layout_combo.addItem("Upstream original", "classic")
        self.ui_layout_combo.setToolTip(
            "\"Upstream original\" shows the settings window exactly as "
            "the upstream project ships it (fork-only options keep their "
            "saved values but have no controls there). You can also "
            "launch it once with: python -m earthwall.gui --classic")
        self.ui_layout_combo.currentIndexChanged.connect(
            self._on_ui_layout_changed)
        ui_row.addWidget(self.ui_layout_combo, stretch=1)
        self.ui_layout_note = QLabel("")
        self.ui_layout_note.setStyleSheet("color:#888;")
        ui_row.addWidget(self.ui_layout_note)

        for w in (self.performance_panel, graphics_box, ui_box):
            gen_layout.insertWidget(insert_at, w)
            insert_at += 1

        # ---- Maps & Layers tab ----------------------------------------
        ml_page = QWidget()
        ml_layout = QVBoxLayout(ml_page)

        map_box = QGroupBox("World map")
        map_column = QVBoxLayout(map_box)
        map_row = QHBoxLayout()
        map_column.addLayout(map_row)
        map_row.addWidget(QLabel("Render:"))
        self.map_combo = QComboBox()
        self.map_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.map_combo.currentIndexChanged.connect(self._on_map_combo_changed)
        map_row.addWidget(self.map_combo, stretch=1)
        manage_maps_btn = QPushButton("Manage Maps…")
        manage_maps_btn.setToolTip(
            "Import your own day/night image pair, delete imported maps, "
            "or download the extra built-in imagery.")
        manage_maps_btn.clicked.connect(
            lambda _=False: self._maps_dialog.exec())
        map_row.addWidget(manage_maps_btn)

        # Only shown with Real view chosen (_refresh_real_view_row).
        self.real_view_row = QWidget()
        real_column = QVBoxLayout(self.real_view_row)
        real_column.setContentsMargins(0, 0, 0, 0)
        real_row = QHBoxLayout()
        real_column.addLayout(real_row)
        self.real_view_status = QLabel("")
        self.real_view_status.setWordWrap(True)
        self.real_view_status.setStyleSheet("color:#888;")
        real_row.addWidget(self.real_view_status, stretch=1)
        real_row.addWidget(QLabel("New pictures every"))
        self.real_view_minutes = QComboBox()
        for minutes in (10, 20, 30, 60, 120, 180):
            self.real_view_minutes.addItem(
                f"{minutes} min" if minutes < 60 else f"{minutes // 60} h",
                userData=minutes)
        self.real_view_minutes.setToolTip(
            "Each time, 100-300 MB is downloaded and one processor core "
            "works for one or two minutes, in the background. Nothing is "
            "fetched while the wallpaper isn't being updated.")
        self.real_view_minutes.currentIndexChanged.connect(
            self._on_real_view_minutes)
        real_row.addWidget(self.real_view_minutes)
        detail_row = QHBoxLayout()
        real_column.addLayout(detail_row)
        self.real_view_detail = QCheckBox("Finer detail when zoomed in")
        self.real_view_detail.setToolTip(
            "Zoomed in about 3 times or more, the wallpaper's own part of "
            "the world is fetched as sharp as the satellite saw it, up to "
            "1 km per pixel instead of 5. For North and South America, in "
            "daylight. Far zoomed in, it adds up to about 200 MB each time.")
        self.real_view_detail.toggled.connect(self._on_real_view_detail)
        detail_row.addWidget(self.real_view_detail)
        self.real_view_detail_status = QLabel("")
        self.real_view_detail_status.setStyleSheet("color:#888;")
        detail_row.addWidget(self.real_view_detail_status, stretch=1)
        map_column.addWidget(self.real_view_row)
        ml_layout.addWidget(map_box)

        layers_box = QGroupBox("Layers")
        grid = QGridLayout(layers_box)
        grid.setColumnStretch(1, 1)
        self._layer_status: dict[str, QLabel] = {}

        def add_layer_row(row: int, toggles: list[QWidget], key: str,
                          dialog: QDialog, name: str | None = None) -> None:
            cell = QHBoxLayout()
            if name is not None:
                label = QLabel(name)
                label.setStyleSheet("font-weight: bold;")
                cell.addWidget(label)
            for t in toggles:
                cell.addWidget(t)
            cell.addStretch()
            grid.addLayout(cell, row, 0)
            status = QLabel("")
            status.setStyleSheet("color:#888;")
            self._layer_status[key] = status
            grid.addWidget(status, row, 1)
            btn = QPushButton("Advanced…")
            btn.clicked.connect(lambda _=False, d=dialog: (
                d.exec(), self._refresh_layer_status()))
            grid.addWidget(btn, row, 2)

        add_layer_row(0, [self.night_view_check], "daynight",
                      self._daynight_dialog)
        add_layer_row(1, [self.clouds_check], "clouds", self._clouds_dialog)
        add_layer_row(2, [self.hurricanes_check, self.earthquakes_check],
                      "hazards", self._hazards_dialog)
        add_layer_row(3, [], "weather", self._weather_dialog,
                      name="City weather")
        add_layer_row(4, [], "sky", self._sky_dialog, name="Sky")
        add_layer_row(5, [], "moon", self._moon_dialog, name="Moon")
        ml_layout.addWidget(layers_box)
        ml_layout.addStretch()

        # ---- Location tab ---------------------------------------------
        loc_page = QWidget()
        loc_layout = QVBoxLayout(loc_page)
        loc_layout.addWidget(self.location_panel)
        cities_box = QGroupBox("Cities")
        cities_layout = QVBoxLayout(cities_box)
        cities_row = QHBoxLayout()
        self.cities_summary = QLabel("")
        cities_row.addWidget(self.cities_summary, stretch=1)
        manage_cities_btn = QPushButton("Manage Cities…")
        manage_cities_btn.clicked.connect(lambda: (
            self._cities_dialog.exec(), self._refresh_city_summary()))
        cities_row.addWidget(manage_cities_btn)
        cities_layout.addLayout(cities_row)

        from PySide6.QtWidgets import QSlider
        text_row = QHBoxLayout()
        text_row.addWidget(QLabel("Marker text size:"))
        self.text_scale_slider = QSlider(Qt.Horizontal)
        self.text_scale_slider.setRange(50, 300)  # 0.5x - 3.0x
        self.text_scale_slider.setToolTip(
            "Scales the text of city labels, earthquake magnitude numbers, "
            "and storm names on the wallpaper. Marker dots and glyphs keep "
            "their own size (per-city and per-hazard size controls still "
            "apply on top).")
        self.text_scale_slider.valueChanged.connect(self._on_text_scale_changed)
        text_row.addWidget(self.text_scale_slider, stretch=1)
        self.text_scale_value = QLabel("100%")
        self.text_scale_value.setMinimumWidth(44)
        text_row.addWidget(self.text_scale_value)
        cities_layout.addLayout(text_row)
        loc_layout.addWidget(cities_box)
        loc_layout.addStretch()

        # ---- Remote tab -----------------------------------------------
        self.remote_tab = RemoteTab(
            self.data_refresher.wake,
            lambda: int(self.settings.get("real_view_minutes", 30)))

        # ---- Assemble the tabs ----------------------------------------
        tabs.addTab(self._make_scrollable(general_page), "General")
        tabs.addTab(self._make_scrollable(ml_page), "Maps && Layers")
        tabs.addTab(self._make_scrollable(self.projection_tab), "Projection")
        tabs.addTab(self._make_scrollable(loc_page), "Location")
        tabs.addTab(self._make_scrollable(displays_page), "Display")
        tabs.addTab(self._make_scrollable(self.remote_tab), "Remote")

        # Keep every page and popup within a sane width: wrap long labels
        # and stop combos sizing themselves to their longest item, so no
        # tab ever needs a horizontal scrollbar.
        for page in (general_page, ml_page, self.projection_tab, loc_page,
                     displays_page, self._daynight_dialog,
                     self._clouds_dialog, self._hazards_dialog,
                     self._weather_dialog, self._sky_dialog,
                     self._moon_dialog, self._maps_dialog,
                     self._cities_dialog):
            self._compact_widths(page)

    @staticmethod
    def _compact_widths(root: QWidget) -> None:
        """Post-process a page/dialog so no single widget can force the
        layout wider than the window: long labels word-wrap, and combo
        boxes stop demanding the width of their longest item (the popup
        list still shows items in full)."""
        from PySide6.QtWidgets import QAbstractSpinBox, QSizePolicy

        for label in root.findChildren(QLabel):
            if len(label.text()) > 60:
                label.setWordWrap(True)
                # A wrapped label must also be allowed to shrink, and -
                # because Qt still propagates the unwrapped single-line
                # width through group-box size hints - hard-capped.
                pol = label.sizePolicy()
                pol.setHorizontalPolicy(QSizePolicy.Ignored)
                label.setSizePolicy(pol)
                label.setMaximumWidth(640)
        for combo in root.findChildren(QComboBox):
            combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(12)
        for spin in root.findChildren(QAbstractSpinBox):
            # A range like "up to 1,000,000,000 km" otherwise sizes the
            # box to fit its widest possible value.
            if spin.minimumSizeHint().width() > 140:
                spin.setMaximumWidth(160)

    def _make_dialog(self, title: str, *widgets: QWidget) -> QDialog:
        dlg = QDialog(self)
        dlg.setWindowTitle(f"EarthWall - {title}")
        layout = QVBoxLayout(dlg)
        for w in widgets:
            layout.addWidget(w)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)
        return dlg

    # ------------------------------------------------------- fork wiring
    def _fork_changed(self) -> None:
        """Change handler for every fork panel. Panels write their own
        settings keys first; here we sync upstream's (hidden) longitude
        widgets - both UIs edit settings["center_lon"] and upstream's
        _on_settings_changed writes its own widgets' values back - then
        run the normal changed path."""
        lon = int(round(self.settings.get("center_lon", 0.0)))
        for w in (self.center_lon_spin, self.center_lon_slider):
            w.blockSignals(True)
            w.setValue(lon)
            w.blockSignals(False)
        if hasattr(self, "longitude_view_slider"):
            self.longitude_view_slider.blockSignals(True)
            self.longitude_view_slider.setValue(lon)
            self.longitude_view_slider.blockSignals(False)
        # Cross-panel dependencies (e.g. atmosphere glow needs the globe
        # projection; view_<body> tracking freezes the distance control).
        for panel in (self.projection_tab, self.location_panel,
                      self.sky_panel, self.moon_panel):
            panel.update_dependent()
        self._on_settings_changed()

    # ------------------------------------------------------- storm tracking
    #
    # Set from the tray menu's "Track Storm" list (see gui.py) - centers
    # the view tightly on one storm's current position, forecast track,
    # cone (if already shown), and model noodles, temporarily forcing
    # hurricanes/noodles on if they were off, and restores every touched
    # setting when tracking stops. Only one storm at a time; picking a
    # different storm switches directly without restoring in between
    # (the ORIGINAL pre-tracking snapshot is kept, not overwritten, so a
    # chain of switches still restores correctly at the end).

    def currently_tracked_storm_id(self) -> str | None:
        return self._tracked_storm_id

    def track_storm(self, storm: dict) -> None:
        storm_id = storm.get("id")
        bin_no = storm.get("bin_number")
        if not storm_id or not bin_no:
            return

        if self._pre_track_snapshot is None:
            # First toggle-on: capture the true "normal" state once, so
            # switching between storms later doesn't drift the baseline.
            self._pre_track_snapshot = {
                "center_mode": self.settings.get("center_mode"),
                "center_lat_mode": self.settings.get("center_lat_mode"),
                "center_lon": self.settings.get("center_lon"),
                "center_lat": self.settings.get("center_lat"),
                "view_zoom": self.settings.get("view_zoom"),
                "show_hurricanes": self.settings.get("show_hurricanes"),
                "hazard_style": dict(self.settings.get("hazard_style") or {}),
            }

        hstyle = dict(self.settings.get("hazard_style") or {})
        model_ids = hstyle.get("hur_model_ids") or list(hazards_module.DEFAULT_MODEL_IDS)

        # Fetch fresh geometry to frame - track/cone/models the same way
        # gui_worker.py would for a real render, so the frame matches
        # what's about to be drawn.
        points = [(storm["lon"], storm["lat"])]
        try:
            points += hazards_module.fetch_forecast_track(bin_no)
        except Exception:
            pass
        if hstyle.get("hur_show_cone"):
            try:
                for ring in hazards_module.fetch_forecast_cone(bin_no):
                    points += ring
            except Exception:
                pass
        try:
            for pts in hazards_module.fetch_model_tracks(storm_id, model_ids).values():
                points += pts
        except Exception:
            pass

        width, height = self._current_resolution()
        center_lon, center_lat, zoom = _fit_view_to_points(
            self.settings.get("projection", "equirectangular"), points,
            width, height,
            globe_view_distance_km=self.settings.get("globe_view_distance_km", 0.0),
            straight_equator=self.settings.get("center_straight_equator", False))

        self.settings["center_mode"] = "fixed"
        self.settings["center_lat_mode"] = "custom"
        self.settings["center_lon"] = center_lon
        self.settings["center_lat"] = center_lat
        self.settings["view_zoom"] = zoom
        self.settings["show_hurricanes"] = True
        hstyle["hur_show_models"] = True
        hstyle["hur_model_ids"] = model_ids
        self.settings["hazard_style"] = hstyle

        self._tracked_storm_id = storm_id
        settings_module.save_settings(self.settings)
        self._refresh_ui_without_signals()
        self.hazard_extras_panel.set_tracking_display(
            f"{storm.get('name', 'Unnamed')} ({storm.get('category', '?')})")
        self._trigger_manual_update()

    def stop_tracking(self) -> None:
        if self._pre_track_snapshot is None:
            return
        self.settings.update(self._pre_track_snapshot)
        self._pre_track_snapshot = None
        self._tracked_storm_id = None
        settings_module.save_settings(self.settings)
        self._refresh_ui_without_signals()
        self.hazard_extras_panel.set_tracking_display(None)
        self._trigger_manual_update()

    def _refresh_ui_without_signals(self) -> None:
        """Repopulate every widget from self.settings without treating
        the refresh itself as a user edit. Needed because
        _load_settings_into_ui() isn't perfectly signal-isolated widget
        by widget: `self._initializing` is upstream's OWN reentrancy
        guard (see e.g. _on_active_monitor_changed) that every settings-
        changed handler already checks - reusing it here suppresses the
        whole chain instead of relying on individual blockSignals calls,
        which is what the initial window-construction load already does
        implicitly (it runs during __init__ while _initializing is True)."""
        was_initializing = self._initializing
        self._initializing = True
        try:
            self._load_settings_into_ui()
        finally:
            self._initializing = was_initializing

    def _open_advanced_graphics(self) -> None:
        from .gui_benchmark import AdvancedGraphicsDialog

        def sync() -> None:
            settings_module.save_settings(self.settings)
            self._schedule_preview_update()
        AdvancedGraphicsDialog(self, self.settings, self.cities, sync).exec()

    def _on_ui_layout_changed(self, *_a) -> None:
        if self._initializing:
            return
        self.settings["ui_layout"] = self.ui_layout_combo.currentData()
        settings_module.save_settings(self.settings)
        self.ui_layout_note.setText(
            "Takes effect next launch" if
            self.settings["ui_layout"] == "classic" else "")

    def _on_text_scale_changed(self, value: int) -> None:
        self.text_scale_value.setText(f"{value}%")
        if self._initializing:
            return
        self.settings["marker_text_scale"] = value / 100.0
        self._fork_changed()

    def _on_fork_maps_downloaded(self) -> None:
        self._refresh_map_list()
        self.location_panel.refresh_map_image()
        self._schedule_preview_update()

    def _on_map_combo_changed(self, *_a) -> None:
        if self._initializing:
            return
        map_id = self.map_combo.currentData()
        if not map_id:
            return
        # Drive upstream's list selection so its handler does the real
        # work (settings write, delete-button state, preview refresh).
        for i in range(self.map_list.count()):
            item = self.map_list.item(i)
            if item.data(Qt.UserRole) == map_id:
                self.map_list.setCurrentItem(item)
                break

    def _on_real_view_minutes(self, *_a) -> None:
        if self._initializing:
            return
        self.settings["real_view_minutes"] = self.real_view_minutes.currentData()
        settings_module.save_settings(self.settings)
        self.data_refresher.update_context(self.settings, self.cities)

    def _on_real_view_detail(self, on: bool) -> None:
        if self._initializing:
            return
        self.settings["real_view_detail"] = bool(on)
        settings_module.save_settings(self.settings)
        self.data_refresher.update_context(self.settings, self.cities)
        self._refresh_real_view_row()

    def _refresh_real_view_row(self) -> None:
        chosen = self.settings.get("map_set") == realview.MAP_ID
        if self.real_view_row.isHidden() == chosen:
            self.real_view_row.setVisible(chosen)
        if not chosen:
            return
        text = realview.status_text()
        if self.real_view_status.text() != text:
            self.real_view_status.setText(text)
        text = realview.close_up_text(self.settings)
        if self.real_view_detail_status.text() != text:
            self.real_view_detail_status.setText(text)

    # ------------------------------------------------- upstream overrides
    def _refresh_map_list(self) -> None:
        super()._refresh_map_list()
        if not hasattr(self, "map_combo"):
            return
        self.map_combo.blockSignals(True)
        self.map_combo.clear()
        for map_id, info in maps_module.list_map_sets().items():
            self.map_combo.addItem(info.get("name", map_id), userData=map_id)
        idx = self.map_combo.findData(self.settings.get("map_set"))
        self.map_combo.setCurrentIndex(max(0, idx))
        self.map_combo.blockSignals(False)
        if hasattr(self, "map_download_box"):
            self.map_download_box.refresh_status()

    def _on_map_selected(self, current, _prev) -> None:
        super()._on_map_selected(current, _prev)
        if hasattr(self, "_layer_status"):
            self._refresh_layer_status()
        if current is not None and hasattr(self, "map_combo"):
            self.map_combo.blockSignals(True)
            idx = self.map_combo.findData(current.data(Qt.UserRole))
            self.map_combo.setCurrentIndex(max(0, idx))
            self.map_combo.blockSignals(False)
            self.location_panel.refresh_map_image()

    def _refresh_city_table(self) -> None:
        super()._refresh_city_table()
        if hasattr(self, "cities_summary"):
            self._refresh_city_summary()

    def _refresh_city_summary(self) -> None:
        n = len(self.cities)
        weather_n = sum(1 for c in self.cities if c.get("show_weather"))
        text = f"{n} city marker{'s' if n != 1 else ''}"
        if weather_n:
            text += f" ({weather_n} with weather)"
        self.cities_summary.setText(text)

    def _load_settings_into_ui(self) -> None:
        super()._load_settings_into_ui()
        for panel in (self.projection_tab, self.location_panel,
                      self.sky_panel, self.moon_panel,
                      self.night_extras_panel, self.cloud_extras_panel,
                      self.hazard_extras_panel, self.performance_panel):
            panel.load_from_settings()
        self.ui_layout_combo.blockSignals(True)
        idx = self.ui_layout_combo.findData(
            self.settings.get("ui_layout", "fork"))
        self.ui_layout_combo.setCurrentIndex(max(0, idx))
        self.ui_layout_combo.blockSignals(False)
        self.text_scale_slider.blockSignals(True)
        pct = int(round(float(self.settings.get("marker_text_scale", 1.0)) * 100))
        self.text_scale_slider.setValue(pct)
        self.text_scale_value.setText(f"{pct}%")
        self.text_scale_slider.blockSignals(False)
        self.real_view_minutes.blockSignals(True)
        idx = self.real_view_minutes.findData(
            int(self.settings.get("real_view_minutes", 30)))
        self.real_view_minutes.setCurrentIndex(idx if idx >= 0 else 2)
        self.real_view_minutes.blockSignals(False)
        self.real_view_detail.blockSignals(True)
        self.real_view_detail.setChecked(
            bool(self.settings.get("real_view_detail", False)))
        self.real_view_detail.blockSignals(False)
        self._refresh_layer_status()
        self._refresh_city_summary()

    def _on_settings_changed(self, *_args) -> None:
        super()._on_settings_changed(*_args)
        if not self._initializing and hasattr(self, "_layer_status"):
            self._refresh_layer_status()

    def _cloud_status_text(self) -> str:
        s = self.settings
        if realview.drawn_with(s):
            return "Real view has its own"
        if not s.get("live_clouds"):
            return "off"
        age = clouds_module.cloud_data_age_seconds()
        if age is None:
            return "on - not downloaded yet"
        text = (f"on - data {int(age // 60)} min old" if age < 3600
                else f"on - data {age / 3600:.1f} h old")
        if (s.get("cloud_source", "noaa") == "noaa"
                and clouds_module.cloud_source_showing() == "ready"):
            text += " (backup source)"
        return text

    def _refresh_layer_status(self) -> None:
        s = self.settings
        self._refresh_real_view_row()
        if s.get("night_view", True) and realview.drawn_with(s):
            self._layer_status["daynight"].setText("as the sun really stands")
        elif s.get("night_view", True):
            self._layer_status["daynight"].setText(
                f"twilight {int(s.get('twilight_width_deg', 7))}°, "
                f"darkness {int(s.get('night_darkness', 0.85) * 100)}%")
        else:
            self._layer_status["daynight"].setText("off - full daylight map")

        self._layer_status["clouds"].setText(self._cloud_status_text())

        parts = []
        if s.get("show_hurricanes"):
            parts.append("storms on")
        if s.get("show_earthquakes"):
            parts.append(f"quakes M{s.get('earthquake_min_mag', 4.5):g}+ "
                         f"past {s.get('earthquake_period', 'week')}")
        self._layer_status["hazards"].setText(
            ", ".join(parts) if parts else "off")

        weather_n = sum(1 for c in self.cities if c.get("show_weather"))
        units = s.get("temp_units", "C")
        self._layer_status["weather"].setText(
            f"shown for {weather_n} of {len(self.cities)} cities (°{units})"
            if weather_n else "off - enable per city")

        self._layer_status["sky"].setText(self.sky_panel.summary())
        self._layer_status["moon"].setText(self.moon_panel.summary())

    def _on_clock_tick(self) -> None:
        """Upstream's once-a-second tick, plus the clouds' age."""
        super()._on_clock_tick()
        if self.isVisible() and hasattr(self, "_layer_status"):
            self._refresh_real_view_row()
            text = self._cloud_status_text()
            if self._layer_status["clouds"].text() != text:
                self._layer_status["clouds"].setText(text)

    def shutdown(self) -> None:
        self.remote_tab.shutdown()
        super().shutdown()

    def refresher_for_renders(self):
        return self._refresher_if_ready()

    def _refresher_if_ready(self):
        """The background refresher for a render to read from, or None (=
        fetch in the render itself) until it has been through every feed
        once - or the first wallpaper after launch would lack them."""
        self.data_refresher.update_context(self.settings, self.cities)
        ready = self.data_refresher.snapshot()["complete"]
        return self.data_refresher if ready else None

    def _on_display_power(self, on: bool) -> None:
        if on and self._update_pending:
            # Give the desktop a moment to settle after wake, then catch
            # up right away instead of waiting for the next timer tick.
            self._update_pending = False
            QTimer.singleShot(1500, self.trigger_update)

    def _render_thread_priority(self):
        if self.settings.get("render_priority", "low") == "low":
            return QThread.LowestPriority
        return QThread.InheritPriority

    def trigger_update(self, *_qt_args) -> None:
        """Upstream's trigger_update plus the fork's display-off pause,
        paced auto-rendering, and render thread priority."""
        if self._worker is not None and self._worker.isRunning():
            return  # a render is already in flight, skip this tick
        manual = getattr(self, "_manual_update", False)
        if self.settings.get("pause_on_fullscreen") and not manual:
            try:
                from .fullscreen import is_fullscreen_window_active
                if is_fullscreen_window_active():
                    self.status_label.setText(
                        "Update skipped - fullscreen app is active")
                    return
            except Exception:
                pass  # detection failure = fall through to normal render
        watcher = getattr(self, "_power_watcher", None)
        if (self.settings.get("pause_when_display_off", True) and not manual
                and watcher is not None and not watcher.display_on):
            self._update_pending = True
            self.status_label.setText("Update waiting - display is off")
            return
        width, height = self._current_resolution()
        output_path = pick_next_wallpaper_path(WALLPAPER_BASE)
        # Paced (spread-over-time) rendering applies only to the steady-
        # state auto-update ticks. The FIRST render after launch always
        # runs at full speed - with pacing set to minutes it would look
        # like the app hangs at "Rendering…" on every startup, and there's
        # no wallpaper on screen yet worth being gentle for.
        paced = not manual and getattr(self, "_first_render_done", False)
        self._first_render_done = True
        paced_secs = int(self.settings.get("paced_render_seconds", 0) or 0)
        if paced and paced_secs > 0:
            self.status_label.setText(
                f"Rendering (paced over ~{paced_secs}s to stay light on the CPU)…")
        else:
            self.status_label.setText("Rendering…")
        self._worker = RenderWorker(
            dict(self.settings), list(self.cities), str(output_path),
            width, height, apply_wallpaper=True,
            monitor_layout=self._render_layout(),
            paced=paced,
            data_refresher=self._refresher_if_ready(),
        )
        self._worker.finished_ok.connect(self._on_render_done)
        self._worker.finished_err.connect(self._on_render_error)
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.finished.connect(self._clear_worker_ref)
        self._worker.start(self._render_thread_priority())
        self._update_busy_indicator()

    def trigger_preview_update(self) -> None:
        """Upstream's preview render, started at the fork's configured
        thread priority."""
        if self._preview_worker is not None and self._preview_worker.isRunning():
            self._preview_debounce.start(PREVIEW_DEBOUNCE_MS)
            return
        pw, ph = self._preview_render_size()
        self._preview_worker = RenderWorker(
            dict(self.settings), list(self.cities), str(PREVIEW_OUTPUT),
            pw, ph, apply_wallpaper=False,
            monitor_layout=self._render_layout(),
            is_preview=True,
            data_refresher=self._refresher_if_ready(),
        )
        self._preview_worker.finished_ok.connect(self._on_preview_render_done)
        self._preview_worker.finished_err.connect(self._on_render_error)
        self._preview_worker.finished.connect(self._preview_worker.deleteLater)
        self._preview_worker.finished.connect(self._clear_preview_worker_ref)
        self._preview_worker.start(self._render_thread_priority())
        self._update_busy_indicator()
