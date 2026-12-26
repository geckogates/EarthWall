"""
The fork's settings panels, kept out of the window modules on purpose:
each panel is a self-contained widget that reads/writes the shared
settings dict directly and reports changes through a single callback, so
the hosting window only needs a handful of lines to place them. That
keeps the fork's UI code separate from upstream's gui_main_window.py.

Panels (matching the reorganized 5-tab window in gui_settings_window.py):

- ProjectionTab:    projection, zoom, fill, globe view distance,
                    background colour - the whole Projection tab.
- LocationPanel:    the view center - tracking modes (follow sun / moon /
                    storm / planet, rotating), latitude mode, and the
                    click-to-pick mini map with lon/lat sliders/presets.
- SkyPanel:         star field, twilight glow, atmosphere glow, sun
                    ground marker (the Sky layer's Advanced popup).
- MoonPanel:        moon phase icon, moonlight, moon ground marker (the
                    Moon layer's Advanced popup).
- NightExtrasPanel: fork additions to the Day/Night layer popup (city
                    light brightness, night-side cloud darkening).
- PerformancePanel: render CPU priority, paced auto-rendering,
                    display-off pause (hosted on the General tab).

Every control writes its settings key immediately and then calls
`on_change()` - the hosting window's normal settings-changed handler -
which persists the dict and schedules preview/wallpaper refreshes.
Cross-panel dependencies (e.g. atmosphere glow only applies to the globe
projection) are resolved by reading the shared settings dict, never
another panel's widgets, so panels stay independent.
"""
from __future__ import annotations

import math
from typing import Callable

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox, QColorDialog, QComboBox, QDoubleSpinBox, QFormLayout,
    QGroupBox, QHBoxLayout, QLabel, QPushButton, QSlider, QSpinBox,
    QVBoxLayout, QWidget,
)

from . import hazards as hazards_module
from . import maps as maps_module
from . import planets as planets_module
from . import projections as projections_module
from .gui_map_pick import MapPickWidget

CENTER_MODES = [("Fixed point (pick on the map below)", "fixed"),
                ("Subsolar point (follow the sun)", "subsolar"),
                ("Subsolar antipode (night side)", "antisolar"),
                ("Sublunar point (follow the moon)", "sublunar"),
                ("Sublunar antipode", "antilunar"),
                ("Strongest storm (hurricane tracker)", "storm"),
                ("Rotating (drift over time)", "rotating")]
CENTER_MODES += [(f"View from {planets_module.DISPLAY_NAMES[b]} (live)",
                  f"view_{b}")
                 for b in planets_module.BODIES]

_SUN_MOON_MODES = ("subsolar", "antisolar", "sublunar", "antilunar", "storm",
                   *(f"view_{b}" for b in planets_module.BODIES))
_VIEWPOINT_MODES = tuple(f"view_{b}" for b in planets_module.BODIES)

GLOBE_DISTANCE_PRESETS = projections_module.GLOBE_DISTANCE_PRESETS


class _SettingsPanel(QWidget):
    """Shared plumbing: a `_loading` guard so populating widgets from
    settings never echoes back into the settings dict."""

    def __init__(self, settings: dict, on_change: Callable[[], None]):
        super().__init__()
        self.settings = settings
        self._on_change = on_change
        self._loading = False

    def _changed(self) -> None:
        if self._loading:
            return
        self._write_settings()
        self.update_dependent()
        self._on_change()

    # Subclasses implement:
    def _write_settings(self) -> None: ...
    def update_dependent(self) -> None: ...
    def load_from_settings(self) -> None: ...


class ProjectionTab(_SettingsPanel):
    def __init__(self, settings: dict, on_change: Callable[[], None]):
        super().__init__(settings, on_change)
        layout = QVBoxLayout(self)

        proj_box = QGroupBox("Projection")
        proj_layout = QVBoxLayout(proj_box)
        proj_row = QHBoxLayout()
        proj_row.addWidget(QLabel("Project the map as:"))
        self.projection_combo = QComboBox()
        for pid, label in projections_module.display_choices():
            self.projection_combo.addItem(label, userData=pid)
        self.projection_combo.currentIndexChanged.connect(self._changed)
        proj_row.addWidget(self.projection_combo, stretch=1)
        proj_row.addWidget(QLabel("Background:"))
        self.background_btn = QPushButton()
        self.background_btn.setFixedSize(48, 24)
        self.background_btn.setToolTip(
            "Fill colour around non-rectangular projections (globe, ellipses).")
        self.background_btn.clicked.connect(self._pick_background)
        proj_row.addWidget(self.background_btn)
        proj_layout.addLayout(proj_row)

        zoom_row = QHBoxLayout()
        zoom_row.addWidget(QLabel("Zoom:"))
        self.zoom_slider = QSlider(Qt.Horizontal)
        self.zoom_slider.setRange(int(projections_module.ZOOM_MIN * 100),
                                  int(projections_module.ZOOM_MAX * 100))
        self.zoom_slider.setToolTip(
            "Works with every projection: zooms in around the view center "
            "(Location tab). On the globe it moves the camera closer.")
        self.zoom_slider.valueChanged.connect(self._on_zoom_moved)
        zoom_row.addWidget(self.zoom_slider, stretch=1)
        self.zoom_value_label = QLabel("1.0x")
        self.zoom_value_label.setMinimumWidth(40)
        zoom_row.addWidget(self.zoom_value_label)
        zoom_reset_btn = QPushButton("Reset")
        zoom_reset_btn.clicked.connect(lambda: self.zoom_slider.setValue(100))
        zoom_row.addWidget(zoom_reset_btn)
        proj_layout.addLayout(zoom_row)

        self.fill_check = QCheckBox(
            "Fill the screen with the map (no letterbox)")
        self.fill_check.setToolTip(
            "The projection continues past ±180° and over the poles until "
            "it fills the monitor. Van der Grinten, Mollweide… normally "
            "leave letterbox background around their outline; this keeps "
            "the map at its normal size and continues the world (wrapping "
            "around) into that space instead. The globe keeps its "
            "background - there's nothing beyond its edge to show.")
        self.fill_check.toggled.connect(self._changed)
        proj_layout.addWidget(self.fill_check)

        poles_row = QHBoxLayout()
        poles_row.addSpacing(22)
        self.fill_poles_check = QCheckBox("Also continue past the poles")
        self.fill_poles_check.setToolTip(
            "Unchecked, the world only repeats east-west and the "
            "background stays above/below the map.")
        self.fill_poles_check.toggled.connect(self._changed)
        poles_row.addWidget(self.fill_poles_check)
        proj_layout.addLayout(poles_row)

        dist_row = QHBoxLayout()
        dist_row.addWidget(QLabel("View distance:"))
        self.globe_distance_combo = QComboBox()
        for label, km in GLOBE_DISTANCE_PRESETS:
            self.globe_distance_combo.addItem(label, userData=km)
        self.globe_distance_combo.setToolTip(
            "Globe only. Orthographic is the classic view from infinitely "
            "far away. A real viewing distance shows less of the sphere "
            "the closer it is - low orbit is a tight zoomed-in cap; the "
            "Moon is nearly a full hemisphere already. Zoom 1.0 always "
            "fits the screen the same regardless of distance.")
        self.globe_distance_combo.currentIndexChanged.connect(self._changed)
        dist_row.addWidget(self.globe_distance_combo, stretch=1)
        self.globe_distance_spin = QDoubleSpinBox()
        self.globe_distance_spin.setRange(1.0, 1_000_000_000.0)
        self.globe_distance_spin.setDecimals(0)
        self.globe_distance_spin.setSuffix(" km")
        self.globe_distance_spin.valueChanged.connect(self._changed)
        dist_row.addWidget(self.globe_distance_spin)
        proj_layout.addLayout(dist_row)

        scale_row = QHBoxLayout()
        scale_row.addWidget(QLabel("Globe scale:"))
        self.globe_scale_combo = QComboBox()
        for label, mode in [
            ("Fit the screen", "fit"),
            ("Fit to screen height", "fit_height"),
            ("Fit to screen width", "fit_width"),
            ("Actual size (from view distance)", "actual"),
        ]:
            self.globe_scale_combo.addItem(label, userData=mode)
        self.globe_scale_combo.setToolTip(
            "Globe and dual-globe only. \"Fit\" always sizes the disc to "
            "the screen's smaller side (the classic look). Fit to height/"
            "width fill that dimension - the rest can crop off-screen. "
            "\"Actual size\" shows Earth at its true angular size as seen "
            "from the view distance through the camera view angle below - "
            "a small disc from the Moon, a dot from Mars. Zoom still "
            "multiplies on top.")
        self.globe_scale_combo.currentIndexChanged.connect(self._changed)
        scale_row.addWidget(self.globe_scale_combo, stretch=1)
        proj_layout.addLayout(scale_row)

        angle_row = QHBoxLayout()
        self.view_angle_label = QLabel("View angle:")
        angle_row.addWidget(self.view_angle_label)
        # Logarithmic: slider position t in 0..1000 maps to
        # 0.1° * 1200^(t/1000), i.e. 0.1°-120°. The log scale is what
        # makes the extreme telephoto range usable - realistic views from
        # the outer planets need fractions of a degree to fill a screen.
        self.view_angle_slider = QSlider(Qt.Horizontal)
        self.view_angle_slider.setRange(0, 1000)
        self.view_angle_slider.setToolTip(
            "Camera field of view for \"Actual size\": 120° is an extreme "
            "wide-angle lens (Earth appears small), 60° is a natural view, "
            "fractions of a degree are extreme telephoto (magnifies a "
            "distant Earth). Orthographic distance has no view angle.")
        self.view_angle_slider.valueChanged.connect(self._on_view_angle_moved)
        angle_row.addWidget(self.view_angle_slider, stretch=1)
        self.view_angle_value = QLabel("60°")
        self.view_angle_value.setMinimumWidth(48)
        angle_row.addWidget(self.view_angle_value)
        proj_layout.addLayout(angle_row)

        layout.addWidget(proj_box)
        layout.addStretch()

    _FOV_MIN, _FOV_MAX = 0.1, 120.0

    def _fov_from_slider(self, t: int) -> float:
        return self._FOV_MIN * (self._FOV_MAX / self._FOV_MIN) ** (t / 1000.0)

    def _slider_from_fov(self, fov: float) -> int:
        fov = max(self._FOV_MIN, min(self._FOV_MAX, float(fov)))
        return round(1000.0 * math.log(fov / self._FOV_MIN)
                     / math.log(self._FOV_MAX / self._FOV_MIN))

    def _on_view_angle_moved(self, *_a) -> None:
        fov = self._fov_from_slider(self.view_angle_slider.value())
        self.view_angle_value.setText(
            f"{fov:.2f}°" if fov < 1 else f"{fov:.1f}°")
        self._changed()

    def _on_zoom_moved(self, *_a) -> None:
        self.zoom_value_label.setText(f"{self.zoom_slider.value() / 100:.1f}x")
        self._changed()

    def _pick_background(self) -> None:
        current = QColor(*self.settings.get("background_color", [0, 0, 0]))
        color = QColorDialog.getColor(current, self, "Background colour")
        if color.isValid():
            self.settings["background_color"] = [
                color.red(), color.green(), color.blue()]
            self._update_background_swatch()
            self._on_change()

    def _update_background_swatch(self) -> None:
        r, g, b = self.settings.get("background_color", [0, 0, 0])
        self.background_btn.setStyleSheet(
            f"background-color: rgb({r},{g},{b}); border: 1px solid #888;")

    def _write_settings(self) -> None:
        s = self.settings
        s["projection"] = self.projection_combo.currentData()
        s["view_zoom"] = self.zoom_slider.value() / 100
        s["view_fill"] = self.fill_check.isChecked()
        s["view_fill_poles"] = self.fill_poles_check.isChecked()
        dist = self.globe_distance_combo.currentData()
        s["globe_view_distance_km"] = (
            float(self.globe_distance_spin.value()) if dist == "custom"
            else float(dist))
        s["globe_scale_mode"] = self.globe_scale_combo.currentData()
        s["globe_view_angle_deg"] = self._fov_from_slider(
            self.view_angle_slider.value())

    def load_from_settings(self) -> None:
        s = self.settings
        self._loading = True
        try:
            idx = self.projection_combo.findData(
                s.get("projection", "equirectangular"))
            self.projection_combo.setCurrentIndex(max(0, idx))
            idx = self.globe_scale_combo.findData(
                s.get("globe_scale_mode", "fit"))
            self.globe_scale_combo.setCurrentIndex(max(0, idx))
            fov = float(s.get("globe_view_angle_deg", 60.0))
            self.view_angle_slider.setValue(self._slider_from_fov(fov))
            self.view_angle_value.setText(
                f"{fov:.2f}°" if fov < 1 else f"{fov:.1f}°")
            self.zoom_slider.setValue(int(s.get("view_zoom", 1.0) * 100))
            self.zoom_value_label.setText(
                f"{self.zoom_slider.value() / 100:.1f}x")
            self.fill_check.setChecked(bool(s.get("view_fill", False)))
            self.fill_poles_check.setChecked(bool(s.get("view_fill_poles", True)))

            dist_km = float(s.get("globe_view_distance_km", 0.0))
            idx = self.globe_distance_combo.findData(dist_km)
            if idx >= 0:
                self.globe_distance_combo.setCurrentIndex(idx)
            else:
                custom_idx = self.globe_distance_combo.findData("custom")
                self.globe_distance_combo.setCurrentIndex(max(0, custom_idx))
            self.globe_distance_spin.setValue(dist_km)
            self._update_background_swatch()
        finally:
            self._loading = False
        self.update_dependent()

    def update_dependent(self) -> None:
        self.fill_poles_check.setEnabled(self.fill_check.isChecked())
        is_globe = self.projection_combo.currentData() in (
            "globe", "globe_antipode")
        # view_<body> tracking (Location tab) supplies its own distance.
        is_auto_viewpoint = self.settings.get("center_mode") in _VIEWPOINT_MODES
        self.globe_distance_combo.setEnabled(is_globe and not is_auto_viewpoint)
        self.globe_distance_spin.setEnabled(
            is_globe and not is_auto_viewpoint
            and self.globe_distance_combo.currentData() == "custom")

        self.globe_scale_combo.setEnabled(is_globe)
        # The view angle only means something in "actual size" mode with a
        # finite distance: either an explicit one, or the live distance a
        # view-from-planet tracking mode supplies each render. Orthographic
        # (infinite distance) has no view angle.
        has_distance = (float(self.settings.get("globe_view_distance_km", 0.0)) > 0
                        or is_auto_viewpoint)
        angle_on = (is_globe
                    and self.globe_scale_combo.currentData() == "actual"
                    and has_distance)
        for w in (self.view_angle_label, self.view_angle_slider,
                  self.view_angle_value):
            w.setEnabled(angle_on)


class LocationPanel(_SettingsPanel):
    """View-center controls: what the camera follows, and the fixed pick
    point. City management is hosted separately by the window."""

    def __init__(self, settings: dict, on_change: Callable[[], None]):
        super().__init__(settings, on_change)
        layout = QVBoxLayout(self)

        center_box = QGroupBox("View center")
        center_layout = QVBoxLayout(center_box)

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("Center on:"))
        self.center_mode_combo = QComboBox()
        for label, mode in CENTER_MODES:
            self.center_mode_combo.addItem(label, userData=mode)
        self.center_mode_combo.currentIndexChanged.connect(self._changed)
        mode_row.addWidget(self.center_mode_combo, stretch=1)
        self.rotation_speed_label = QLabel("Speed:")
        mode_row.addWidget(self.rotation_speed_label)
        self.rotation_speed_spin = QDoubleSpinBox()
        self.rotation_speed_spin.setRange(0.05, 60.0)
        self.rotation_speed_spin.setSingleStep(0.25)
        self.rotation_speed_spin.setSuffix(" °/min")
        self.rotation_speed_spin.setToolTip(
            "How fast the view drifts. The map only advances when it "
            "re-renders, so lower the update interval (General tab) for "
            "smoother motion.")
        self.rotation_speed_spin.valueChanged.connect(self._changed)
        mode_row.addWidget(self.rotation_speed_spin)
        center_layout.addLayout(mode_row)

        self.viewpoint_info_label = QLabel("")
        self.viewpoint_info_label.setStyleSheet("color:#888;")
        self.viewpoint_info_label.setWordWrap(True)
        center_layout.addWidget(self.viewpoint_info_label)

        lat_mode_row = QHBoxLayout()
        lat_mode_row.addWidget(QLabel("Latitude follows:"))
        self.lat_mode_combo = QComboBox()
        for label, mode in [
            ("The tracked object / picked location", "object"),
            ("The equator (always 0°)", "equator"),
            ("The latitude slider below (custom)", "custom"),
        ]:
            self.lat_mode_combo.addItem(label, userData=mode)
        self.lat_mode_combo.setToolTip(
            "\"Tracked object\": in the sun/moon/storm modes the view sits "
            "directly above the object (a fully lit globe with no visible "
            "shadow for the subsolar point); in fixed mode it's the picked "
            "location's latitude. \"Equator\": longitude still follows the "
            "object, but the view always stays centered on the equator. "
            "\"Custom\": the latitude slider applies in every mode.")
        self.lat_mode_combo.currentIndexChanged.connect(self._changed)
        lat_mode_row.addWidget(self.lat_mode_combo, stretch=1)
        center_layout.addLayout(lat_mode_row)

        self.straight_equator_check = QCheckBox(
            "Keep the equator straight")
        self.straight_equator_check.setToolTip(
            "Tilting rotates the whole sphere, which bends the equator as "
            "the viewpoint leaves it. This keeps the normal equatorial "
            "view (equator stays a straight horizontal line) and just "
            "pans the camera up or down to center the latitude.")
        self.straight_equator_check.toggled.connect(self._changed)
        center_layout.addWidget(self.straight_equator_check)

        self.map_pick = MapPickWidget()
        self.map_pick.picked.connect(self._on_map_picked)
        center_layout.addWidget(self.map_pick)

        lon_row = QHBoxLayout()
        lon_label = QLabel("Longitude:")
        lon_label.setMinimumWidth(70)
        lon_row.addWidget(lon_label)
        self.center_lon_slider = QSlider(Qt.Horizontal)
        self.center_lon_slider.setRange(-180, 180)
        self.center_lon_spin = QSpinBox()
        self.center_lon_spin.setRange(-180, 180)
        self.center_lon_spin.setSuffix("°")
        self.center_lon_slider.valueChanged.connect(self.center_lon_spin.setValue)
        self.center_lon_spin.valueChanged.connect(self.center_lon_slider.setValue)
        self.center_lon_spin.valueChanged.connect(self._on_coord_changed)
        lon_row.addWidget(self.center_lon_slider)
        lon_row.addWidget(self.center_lon_spin)
        center_layout.addLayout(lon_row)

        lat_row = QHBoxLayout()
        lat_label = QLabel("Latitude:")
        lat_label.setMinimumWidth(70)
        lat_row.addWidget(lat_label)
        self.center_lat_slider = QSlider(Qt.Horizontal)
        self.center_lat_slider.setRange(-90, 90)
        self.center_lat_slider.setToolTip(
            "Tilts the viewpoint north/south of the equator - works for "
            "every projection. 90° looks straight down at the North Pole.")
        self.center_lat_spin = QSpinBox()
        self.center_lat_spin.setRange(-90, 90)
        self.center_lat_spin.setSuffix("°")
        self.center_lat_slider.valueChanged.connect(self.center_lat_spin.setValue)
        self.center_lat_spin.valueChanged.connect(self.center_lat_slider.setValue)
        self.center_lat_spin.valueChanged.connect(self._on_coord_changed)
        lat_row.addWidget(self.center_lat_slider)
        lat_row.addWidget(self.center_lat_spin)
        center_layout.addLayout(lat_row)

        presets_row = QHBoxLayout()
        self._center_preset_buttons = []
        for label, lon, lat in [("Americas", -90, None),
                                 ("Atlantic", 0, None),
                                 ("Asia", 100, None),
                                 ("Pacific", 150, None),
                                 ("North Pole", None, 90),
                                 ("Equator", None, 0),
                                 ("South Pole", None, -90)]:
            btn = QPushButton(label)
            btn.clicked.connect(
                lambda _=False, lo=lon, la=lat: self._apply_preset(lo, la))
            presets_row.addWidget(btn)
            self._center_preset_buttons.append(btn)
        center_layout.addLayout(presets_row)

        layout.addWidget(center_box)

    def _on_coord_changed(self, *_a) -> None:
        self.map_pick.set_center(self.center_lon_spin.value(),
                                 self.center_lat_spin.value())
        self._changed()

    def _on_map_picked(self, lon: float, lat: float) -> None:
        # The pick widget already shows the new pin; just push the values
        # into the spins (their valueChanged handles settings + renders).
        self.center_lon_spin.setValue(round(lon))
        self.center_lat_spin.setValue(round(lat))

    def _apply_preset(self, lon: int | None, lat: int | None) -> None:
        if lon is not None:
            self.center_lon_spin.setValue(lon)
        if lat is not None:
            self.center_lat_spin.setValue(lat)

    def _write_settings(self) -> None:
        s = self.settings
        s["center_mode"] = self.center_mode_combo.currentData()
        s["rotation_speed_deg_per_min"] = self.rotation_speed_spin.value()
        s["center_lat_mode"] = self.lat_mode_combo.currentData()
        s["center_straight_equator"] = self.straight_equator_check.isChecked()
        s["center_lon"] = float(self.center_lon_spin.value())
        s["center_lat"] = float(self.center_lat_spin.value())

    def load_from_settings(self) -> None:
        s = self.settings
        self._loading = True
        try:
            for combo, key, default in [
                (self.center_mode_combo, "center_mode", "fixed"),
                (self.lat_mode_combo, "center_lat_mode", "object"),
            ]:
                idx = combo.findData(s.get(key, default))
                combo.setCurrentIndex(max(0, idx))
            self.straight_equator_check.setChecked(
                bool(s.get("center_straight_equator", False)))
            self.rotation_speed_spin.setValue(
                float(s.get("rotation_speed_deg_per_min", 1.0)))
            lon = int(round(s.get("center_lon", 0.0)))
            lat = int(round(s.get("center_lat", 0.0)))
            self.center_lon_spin.setValue(lon)
            self.center_lon_slider.setValue(lon)
            self.center_lat_spin.setValue(lat)
            self.center_lat_slider.setValue(lat)
            self.map_pick.set_center(lon, lat)
            self.refresh_map_image()
        finally:
            self._loading = False
        self.update_dependent()

    def refresh_map_image(self) -> None:
        info = maps_module.list_map_sets().get(self.settings.get("map_set"))
        if info is not None:
            self.map_pick.set_map_image(info["day_path"])

    def update_dependent(self) -> None:
        mode = self.center_mode_combo.currentData()
        fixed = mode == "fixed"
        follows_target = mode in _SUN_MOON_MODES

        self.center_lon_slider.setEnabled(fixed)
        self.center_lon_spin.setEnabled(fixed)
        self.map_pick.setEnabled(fixed)
        # The latitude slider is live whenever it's what actually drives
        # the view: always in "custom", and in "object" whenever there's
        # no tracked object supplying the latitude (fixed/rotating).
        lat_mode = self.lat_mode_combo.currentData()
        lat_manual = (lat_mode == "custom"
                      or (lat_mode == "object" and not follows_target))
        self.center_lat_slider.setEnabled(lat_manual)
        self.center_lat_spin.setEnabled(lat_manual)
        for btn in self._center_preset_buttons:
            btn.setEnabled(fixed)

        rotating = mode == "rotating"
        self.rotation_speed_label.setEnabled(rotating)
        self.rotation_speed_spin.setEnabled(rotating)

        # The globe ignores "straight equator": panning a sphere just
        # slides the disc off-center and crops it, so it always rotates
        # to the target latitude instead.
        on_globe = self.settings.get("projection") in ("globe", "globe_antipode")
        self.straight_equator_check.setEnabled(not on_globe)

        if mode in _VIEWPOINT_MODES:
            body = mode[len("view_"):]
            lat, lon, dist_km = planets_module.viewpoint(body)
            au = dist_km / planets_module.AU_KM
            is_globe = self.settings.get("projection") in (
                "globe", "globe_antipode")
            self.viewpoint_info_label.setText(
                f"Tracking {planets_module.DISPLAY_NAMES[body]} live: "
                f"sub-point {abs(lat):.1f}°{'N' if lat >= 0 else 'S'} "
                f"{abs(lon):.1f}°{'E' if lon >= 0 else 'W'}, "
                f"{dist_km:,.0f} km away ({au:.3f} AU)"
                + (" - the globe view distance control is disabled while "
                   "this tracks it automatically." if is_globe else
                   " - switch to the Globe projection to see the "
                   "auto-tracked view distance take effect."))
        else:
            self.viewpoint_info_label.setText("")


class SkyPanel(_SettingsPanel):
    """The Sky layer's Advanced popup: stars, glows, sun marker."""

    def __init__(self, settings: dict, on_change: Callable[[], None]):
        super().__init__(settings, on_change)
        layout = QVBoxLayout(self)

        stars_box = QGroupBox("Star field")
        stars_form = QFormLayout(stars_box)
        self.stars_check = QCheckBox(
            "Fill the space around the map with stars")
        self.stars_check.setToolTip(
            "Globe and other non-rectangular projections; replaces the "
            "plain background colour.")
        self.stars_check.toggled.connect(self._changed)
        stars_form.addRow(self.stars_check)
        self.star_density_slider = QSlider(Qt.Horizontal)
        self.star_density_slider.setRange(10, 300)  # 0.1x - 3.0x
        self.star_density_slider.valueChanged.connect(self._changed)
        stars_form.addRow("Star density:", self.star_density_slider)
        layout.addWidget(stars_box)

        glow_box = QGroupBox("Atmosphere")
        glow_form = QFormLayout(glow_box)
        self.glow_check = QCheckBox(
            "Warm twilight glow along the day/night terminator")
        self.glow_check.toggled.connect(self._changed)
        glow_form.addRow(self.glow_check)
        self.atmosphere_check = QCheckBox(
            "Sunlit atmosphere glow around the globe's edge (Globe only)")
        self.atmosphere_check.toggled.connect(self._changed)
        glow_form.addRow(self.atmosphere_check)
        self.atmosphere_intensity_label = QLabel("Glow amount:")
        self.atmosphere_intensity_slider = QSlider(Qt.Horizontal)
        self.atmosphere_intensity_slider.setRange(10, 200)  # 0.1x - 2.0x
        self.atmosphere_intensity_slider.valueChanged.connect(self._changed)
        glow_form.addRow(self.atmosphere_intensity_label,
                         self.atmosphere_intensity_slider)
        layout.addWidget(glow_box)

        marker_box = QGroupBox("Sun ground marker")
        marker_layout = QVBoxLayout(marker_box)
        self.sun_marker_check = QCheckBox(
            "Show an icon directly below the sun (subsolar point)")
        self.sun_marker_check.toggled.connect(self._changed)
        marker_layout.addWidget(self.sun_marker_check)
        layout.addWidget(marker_box)
        layout.addStretch()

    def _write_settings(self) -> None:
        s = self.settings
        s["show_stars"] = self.stars_check.isChecked()
        s["star_density"] = self.star_density_slider.value() / 100
        s["twilight_glow"] = self.glow_check.isChecked()
        s["atmosphere_glow"] = self.atmosphere_check.isChecked()
        s["atmosphere_glow_intensity"] = self.atmosphere_intensity_slider.value() / 100
        s["show_sun_marker"] = self.sun_marker_check.isChecked()

    def load_from_settings(self) -> None:
        s = self.settings
        self._loading = True
        try:
            self.stars_check.setChecked(bool(s.get("show_stars", False)))
            self.star_density_slider.setValue(
                int(s.get("star_density", 1.0) * 100))
            self.glow_check.setChecked(bool(s.get("twilight_glow", False)))
            self.atmosphere_check.setChecked(bool(s.get("atmosphere_glow", False)))
            self.atmosphere_intensity_slider.setValue(
                int(s.get("atmosphere_glow_intensity", 1.0) * 100))
            self.sun_marker_check.setChecked(bool(s.get("show_sun_marker", False)))
        finally:
            self._loading = False
        self.update_dependent()

    def update_dependent(self) -> None:
        self.star_density_slider.setEnabled(self.stars_check.isChecked())
        is_globe = self.settings.get("projection") in ("globe", "globe_antipode")
        self.atmosphere_check.setEnabled(is_globe)
        atmosphere_on = is_globe and self.atmosphere_check.isChecked()
        for widget in (self.atmosphere_intensity_label,
                       self.atmosphere_intensity_slider):
            widget.setEnabled(atmosphere_on)

    def summary(self) -> str:
        parts = []
        if self.settings.get("show_stars"):
            parts.append("stars")
        if self.settings.get("twilight_glow"):
            parts.append("twilight glow")
        if self.settings.get("atmosphere_glow"):
            parts.append("atmosphere")
        if self.settings.get("show_sun_marker"):
            parts.append("sun marker")
        return ", ".join(parts) if parts else "off"


class MoonPanel(_SettingsPanel):
    """The Moon layer's Advanced popup: phase icon, moonlight, marker."""

    def __init__(self, settings: dict, on_change: Callable[[], None]):
        super().__init__(settings, on_change)
        layout = QVBoxLayout(self)

        moon_box = QGroupBox("Moon phase icon")
        moon_form = QFormLayout(moon_box)
        self.moon_check = QCheckBox(
            "Show the current moon phase in a corner of the wallpaper")
        self.moon_check.toggled.connect(self._changed)
        moon_form.addRow(self.moon_check)
        self.moon_pos_combo = QComboBox()
        for label, pos in [("Top right", "top_right"), ("Top left", "top_left"),
                            ("Bottom right", "bottom_right"),
                            ("Bottom left", "bottom_left")]:
            self.moon_pos_combo.addItem(label, userData=pos)
        self.moon_pos_combo.currentIndexChanged.connect(self._changed)
        moon_form.addRow("Corner:", self.moon_pos_combo)
        layout.addWidget(moon_box)

        glow_box = QGroupBox("Moonlight on the night side")
        glow_form = QFormLayout(glow_box)
        glow_form.addRow(QLabel(
            "Lights the part of the night side the Moon is currently "
            "shining on (0 = off)."))
        self.moon_glow_slider = QSlider(Qt.Horizontal)
        self.moon_glow_slider.setRange(0, 200)  # 0x - 2.0x
        self.moon_glow_slider.valueChanged.connect(self._changed)
        glow_form.addRow("Glow amount:", self.moon_glow_slider)
        layout.addWidget(glow_box)

        marker_box = QGroupBox("Moon ground marker")
        marker_layout = QVBoxLayout(marker_box)
        self.moon_marker_check = QCheckBox(
            "Show an icon directly below the moon (sublunar point)")
        self.moon_marker_check.toggled.connect(self._changed)
        marker_layout.addWidget(self.moon_marker_check)
        layout.addWidget(marker_box)
        layout.addStretch()

    def _write_settings(self) -> None:
        s = self.settings
        s["show_moon_phase"] = self.moon_check.isChecked()
        s["moon_position"] = self.moon_pos_combo.currentData()
        s["moon_glow_intensity"] = self.moon_glow_slider.value() / 100
        s["show_moon_marker"] = self.moon_marker_check.isChecked()

    def load_from_settings(self) -> None:
        s = self.settings
        self._loading = True
        try:
            self.moon_check.setChecked(bool(s.get("show_moon_phase", False)))
            idx = self.moon_pos_combo.findData(s.get("moon_position", "top_right"))
            self.moon_pos_combo.setCurrentIndex(max(0, idx))
            self.moon_glow_slider.setValue(
                int(s.get("moon_glow_intensity", 0.0) * 100))
            self.moon_marker_check.setChecked(bool(s.get("show_moon_marker", False)))
        finally:
            self._loading = False
        self.update_dependent()

    def update_dependent(self) -> None:
        self.moon_pos_combo.setEnabled(self.moon_check.isChecked())

    def summary(self) -> str:
        parts = []
        if self.settings.get("show_moon_phase"):
            parts.append("phase icon")
        if self.settings.get("moon_glow_intensity", 0.0) > 0:
            parts.append("moonlight")
        if self.settings.get("show_moon_marker"):
            parts.append("ground marker")
        return ", ".join(parts) if parts else "off"


class CloudExtrasPanel(_SettingsPanel):
    """Fork additions to the Clouds layer's Advanced popup: download
    cadence and the check-on-every-render option."""

    def __init__(self, settings: dict, on_change: Callable[[], None]):
        super().__init__(settings, on_change)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        box = QGroupBox("Downloading")
        form = QFormLayout(box)

        self.source_combo = QComboBox()
        self.source_combo.addItem("Built from NOAA satellite data (hourly)",
                                  userData="noaa")
        self.source_combo.addItem("Ready-made map (every ~3 hours)",
                                  userData="ready")
        self.source_combo.setToolTip(
            "NOAA: EarthWall builds the clouds itself from the hourly "
            "worldwide satellite pictures, compared with the last days so "
            "that snow and cold ground don't show as cloud. About 1 GB of "
            "downloads on the first day, then ~16 MB per update.\n\n"
            "Ready-made: a finished ~7 MB picture from the free "
            "live-cloud-maps service. Also used by itself when NOAA can't "
            "be reached.")
        self.source_combo.currentIndexChanged.connect(self._changed)
        form.addRow("Clouds from:", self.source_combo)

        self.refresh_combo = QComboBox()
        for label, minutes in [("Every 30 minutes", 30),
                                ("Every hour", 60),
                                ("Every 2 hours", 120),
                                ("Every 3 hours", 180),
                                ("Every 6 hours", 360)]:
            self.refresh_combo.addItem(label, userData=minutes)
        self.refresh_combo.setToolTip(
            "How old the downloaded cloud image may get before a refresh "
            "is attempted. Expiry asks the server first whether the image "
            "actually changed (a ~1 KB check), so shorter intervals don't "
            "re-download anything unless there's new data. NOAA publishes "
            "every hour, about 40 minutes after it; the ready-made map "
            "comes out roughly every 3 hours.")
        self.refresh_combo.currentIndexChanged.connect(self._changed)
        form.addRow("Refresh when older than:", self.refresh_combo)

        self.check_on_render_check = QCheckBox(
            "Check for newer cloud data on every render")
        self.check_on_render_check.setToolTip(
            "Each render asks the server whether the cloud image changed "
            "(a ~1 KB fingerprint check; rate-limited to once per 2 "
            "minutes). The full image is only downloaded when it really "
            "is new, so clouds appear the moment the source publishes "
            "instead of when the refresh interval happens to expire.")
        self.check_on_render_check.toggled.connect(self._changed)
        form.addRow(self.check_on_render_check)
        layout.addWidget(box)

    def _write_settings(self) -> None:
        s = self.settings
        s["cloud_source"] = self.source_combo.currentData()
        s["cloud_refresh_minutes"] = self.refresh_combo.currentData()
        s["cloud_check_on_render"] = self.check_on_render_check.isChecked()

    def load_from_settings(self) -> None:
        s = self.settings
        self._loading = True
        try:
            self.source_combo.setCurrentIndex(max(0, self.source_combo.findData(
                s.get("cloud_source", "noaa"))))
            minutes = int(s.get("cloud_refresh_minutes", 180))
            idx = self.refresh_combo.findData(minutes)
            if idx < 0:
                # A hand-edited value not in the presets: closest preset.
                options = [self.refresh_combo.itemData(i)
                           for i in range(self.refresh_combo.count())]
                idx = options.index(min(options, key=lambda m: abs(m - minutes)))
            self.refresh_combo.setCurrentIndex(idx)
            self.check_on_render_check.setChecked(
                bool(s.get("cloud_check_on_render", False)))
        finally:
            self._loading = False

    def update_dependent(self) -> None:
        pass


class HazardExtrasPanel(_SettingsPanel):
    """Fork additions to the Hazards layer's Advanced popup: the forecast
    uncertainty cone and individual numerical-model tracks ("noodles").

    These live nested one level down at settings["hazard_style"][...],
    not at the top level - and upstream's own hazard-style handler (in
    gui_main_window.py, for marker shape/colour/size) reads and writes
    that SAME nested dict independently for its own keys. Both must
    merge rather than clobber: every write here reads the current
    hazard_style dict, updates only this panel's keys on a copy, and
    writes the whole copy back - never replaces it with just this
    panel's keys."""

    def __init__(self, settings: dict, on_change: Callable[[], None],
                on_stop_tracking: Callable[[], None] | None = None):
        super().__init__(settings, on_change)
        self._on_stop_tracking = on_stop_tracking
        self._setting_tracking_display = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        tracking_box = QGroupBox("Storm tracking")
        tracking_layout = QVBoxLayout(tracking_box)
        self.tracking_check = QCheckBox("Not currently tracking a storm")
        self.tracking_check.setEnabled(False)
        self.tracking_check.setToolTip(
            "Set from the tray menu's \"Track Storm\" list - centers the "
            "view tightly on that storm's current position, forecast "
            "track, cone, and model noodles (temporarily forcing "
            "hurricanes and noodles on if they were off), and forces an "
            "immediate wallpaper update. Uncheck to stop and restore "
            "your previous view.")
        self.tracking_check.toggled.connect(self._on_tracking_toggled)
        tracking_layout.addWidget(self.tracking_check)
        layout.addWidget(tracking_box)

        cone_box = QGroupBox("Forecast cone")
        cone_layout = QVBoxLayout(cone_box)
        self.show_cone_check = QCheckBox(
            "Show the forecast uncertainty cone")
        self.show_cone_check.setToolTip(
            "The NHC's own uncertainty cone around the forecast track - "
            "the same shape shown on their official maps.")
        self.show_cone_check.toggled.connect(self._changed)
        cone_layout.addWidget(self.show_cone_check)
        layout.addWidget(cone_box)

        models_box = QGroupBox("Individual model tracks (noodles)")
        models_layout = QVBoxLayout(models_box)
        self.show_models_check = QCheckBox(
            "Show individual numerical-model tracks (\"spaghetti\")")
        self.show_models_check.setToolTip(
            "The raw per-model guidance forecasters look at - GFS, "
            "UKMET, etc - not just NHC's single consensus line. Each "
            "model gets its own colour, with a small legend near the "
            "storm. ECMWF isn't offered here - NHC doesn't publicly "
            "redistribute it (a licensing restriction on their end, not "
            "a gap in this app).")
        self.show_models_check.toggled.connect(self._changed)
        models_layout.addWidget(self.show_models_check)

        self.show_model_labels_check = QCheckBox(
            "Show the model-name legend below the storm")
        self.show_model_labels_check.setToolTip(
            "The small colour-coded list of model names near each storm. "
            "Turn this off to keep the coloured tracks but drop the "
            "name list, e.g. if you already know the colours or want a "
            "cleaner look.")
        self.show_model_labels_check.toggled.connect(self._changed)
        models_layout.addWidget(self.show_model_labels_check)

        note = QLabel("Models to show:")
        note.setStyleSheet("color:#888;")
        models_layout.addWidget(note)

        self._model_checks: dict[str, QCheckBox] = {}
        for model_id, label in hazards_module.MODEL_TRACK_CHOICES:
            cb = QCheckBox(label)
            r, g, b = hazards_module.MODEL_COLORS.get(model_id, (200, 200, 200))
            cb.setStyleSheet(f"color: rgb({r},{g},{b});")
            cb.toggled.connect(self._changed)
            models_layout.addWidget(cb)
            self._model_checks[model_id] = cb
        layout.addWidget(models_box)

    def _hazard_style(self) -> dict:
        return dict(self.settings.get("hazard_style") or {})

    def _write_settings(self) -> None:
        st = self._hazard_style()
        st["hur_show_cone"] = self.show_cone_check.isChecked()
        st["hur_show_models"] = self.show_models_check.isChecked()
        st["hur_show_model_labels"] = self.show_model_labels_check.isChecked()
        st["hur_model_ids"] = [m for m, cb in self._model_checks.items()
                               if cb.isChecked()]
        self.settings["hazard_style"] = st

    def load_from_settings(self) -> None:
        st = self._hazard_style()
        self._loading = True
        try:
            self.show_cone_check.setChecked(bool(st.get("hur_show_cone", False)))
            self.show_models_check.setChecked(bool(st.get("hur_show_models", False)))
            self.show_model_labels_check.setChecked(
                bool(st.get("hur_show_model_labels", True)))
            enabled = set(st.get("hur_model_ids")
                         or [m for m, _ in hazards_module.MODEL_TRACK_CHOICES])
            for model_id, cb in self._model_checks.items():
                cb.setChecked(model_id in enabled)
        finally:
            self._loading = False
        self.update_dependent()

    def update_dependent(self) -> None:
        models_on = self.show_models_check.isChecked()
        self.show_model_labels_check.setEnabled(models_on)
        for cb in self._model_checks.values():
            cb.setEnabled(models_on)

    def set_tracking_display(self, label: str | None) -> None:
        """Called by the window after track_storm()/stop_tracking() -
        not part of the normal settings load/write cycle (tracking state
        isn't persisted), hence the separate guard flag rather than
        `_loading`."""
        self._setting_tracking_display = True
        try:
            if label:
                self.tracking_check.setText(f"Tracking: {label} (uncheck to stop)")
                self.tracking_check.setChecked(True)
            else:
                self.tracking_check.setText("Not currently tracking a storm")
                self.tracking_check.setChecked(False)
            self.tracking_check.setEnabled(bool(label))
        finally:
            self._setting_tracking_display = False

    def _on_tracking_toggled(self, checked: bool) -> None:
        if self._setting_tracking_display:
            return
        if not checked and self._on_stop_tracking:
            self._on_stop_tracking()


class NightExtrasPanel(_SettingsPanel):
    """Fork additions to the Day/Night layer's Advanced popup."""

    def __init__(self, settings: dict, on_change: Callable[[], None]):
        super().__init__(settings, on_change)
        layout = QVBoxLayout(self)
        box = QGroupBox("Night side extras")
        form = QFormLayout(box)
        self.night_light_slider = QSlider(Qt.Horizontal)
        self.night_light_slider.setRange(10, 100)  # 0.1x - 1.0x
        self.night_light_slider.setToolTip(
            "Scales the city-lights layer before the night-darkness "
            "processing above is applied.")
        self.night_light_slider.valueChanged.connect(self._changed)
        form.addRow("City light brightness:", self.night_light_slider)
        self.night_cloud_darken_slider = QSlider(Qt.Horizontal)
        self.night_cloud_darken_slider.setRange(0, 100)
        self.night_cloud_darken_slider.setToolTip(
            "Clouds on the night side are dimmed by this much so they read "
            "as shadowed rather than floating bright over a dark map.")
        self.night_cloud_darken_slider.valueChanged.connect(self._changed)
        form.addRow("Darken clouds at night:", self.night_cloud_darken_slider)
        layout.addWidget(box)

    def _write_settings(self) -> None:
        s = self.settings
        s["night_light_brightness"] = self.night_light_slider.value() / 100
        s["night_cloud_darken"] = self.night_cloud_darken_slider.value() / 100

    def load_from_settings(self) -> None:
        s = self.settings
        self._loading = True
        try:
            self.night_light_slider.setValue(
                int(s.get("night_light_brightness", 1.0) * 100))
            self.night_cloud_darken_slider.setValue(
                int(s.get("night_cloud_darken", 0.55) * 100))
        finally:
            self._loading = False

    def update_dependent(self) -> None:
        pass


class PerformancePanel(_SettingsPanel):
    """Fork performance additions, hosted on the General tab under
    upstream's own Performance box."""

    def __init__(self, settings: dict, on_change: Callable[[], None]):
        super().__init__(settings, on_change)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        box = QGroupBox("Render scheduling")
        form = QFormLayout(box)

        self.priority_combo = QComboBox()
        for label, mode in [("Low - don't compete with games/apps", "low"),
                             ("Normal - finish renders faster", "normal")]:
            self.priority_combo.addItem(label, userData=mode)
        self.priority_combo.setToolTip(
            "Low runs the render thread at the lowest CPU priority, so "
            "it only uses processor time nothing else wants - renders "
            "take a little longer under load, but games and other "
            "programs keep their performance.")
        self.priority_combo.currentIndexChanged.connect(self._changed)
        form.addRow("Render CPU priority:", self.priority_combo)

        self.paced_combo = QComboBox()
        for label, secs in [("Off - render at full speed", 0),
                             ("Spread over ~15 seconds", 15),
                             ("Spread over ~30 seconds", 30),
                             ("Spread over ~1 minute", 60),
                             ("Spread over ~2 minutes", 120)]:
            self.paced_combo.addItem(label, userData=secs)
        self.paced_combo.setToolTip(
            "Automatic updates can render the image in small slices with "
            "pauses between them, spreading the CPU work thinly across "
            "this much time instead of one solid burst - even gentler on "
            "games than low priority alone. Manual updates and previews "
            "always render at full speed.")
        self.paced_combo.currentIndexChanged.connect(self._changed)
        form.addRow("Paced auto-rendering:", self.paced_combo)

        self.display_off_pause_check = QCheckBox(
            "Pause updates while the display is off")
        self.display_off_pause_check.setToolTip(
            "While the display sleeps there's nothing to show, so "
            "scheduled renders wait. The moment the monitor comes back on "
            "the waiting update runs immediately so the wallpaper is "
            "current again. (Windows only; no effect elsewhere.)")
        self.display_off_pause_check.toggled.connect(self._changed)
        form.addRow(self.display_off_pause_check)
        layout.addWidget(box)

    def _write_settings(self) -> None:
        s = self.settings
        s["render_priority"] = self.priority_combo.currentData()
        s["paced_render_seconds"] = self.paced_combo.currentData()
        s["pause_when_display_off"] = self.display_off_pause_check.isChecked()

    def load_from_settings(self) -> None:
        s = self.settings
        self._loading = True
        try:
            idx = self.priority_combo.findData(s.get("render_priority", "low"))
            self.priority_combo.setCurrentIndex(max(0, idx))
            idx = self.paced_combo.findData(s.get("paced_render_seconds", 0))
            self.paced_combo.setCurrentIndex(max(0, idx))
            self.display_off_pause_check.setChecked(
                bool(s.get("pause_when_display_off", True)))
        finally:
            self._loading = False

    def update_dependent(self) -> None:
        pass
