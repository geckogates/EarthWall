from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QPixmap, QColor, QImageReader
from PySide6.QtWidgets import QColorDialog
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDoubleSpinBox, QFormLayout, QFrame, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QListWidget, QListWidgetItem,
    QMainWindow, QMessageBox, QProgressBar, QPushButton, QScrollArea,
    QSlider, QSpinBox, QTableWidget, QTableWidgetItem, QTabWidget,
    QVBoxLayout, QWidget,
)

from . import autostart, maps as maps_module, settings as settings_module
from . import clouds as clouds_module
from . import map_downloader
from . import monitors as monitors_module
from . import planets as planets_module
from . import projections as projections_module
from .gui_city_dialog import CityDialog
from .gui_map_dialog import ImportMapDialog
from .gui_benchmark import AdvancedGraphicsDialog
from .gui_map_pick import MapPickWidget
from .gui_monitor_layout import MonitorLayoutWidget
from .gui_power import DisplayPowerWatcher
from .gui_tooltips import FriendlyToolTips
from .gui_worker import (CloudFetchWorker, MapDownloadWorker, RenderWorker,
                         VIEW_KEYS)

DEFAULT_OUTPUT = Path.home() / ".cache" / "earthwall" / "current.png"
PREVIEW_OUTPUT = Path.home() / ".cache" / "earthwall" / "preview.png"

# Deliberately small - this is what re-renders on every tweak (city added,
# slider dragged, map switched), so it needs to feel instant. The actual
# wallpaper still renders at full resolution via the apply debounce below,
# the timer, and Update Now.
PREVIEW_WIDTH, PREVIEW_HEIGHT = 1280, 640

# How long to wait after the last change before actually re-rendering the
# preview - stops a slider drag from queuing up dozens of renders.
PREVIEW_DEBOUNCE_MS = 350

# How long after the last change before the full-resolution wallpaper is
# re-rendered and applied to the desktop. Longer than the preview debounce
# so you see instant feedback while dragging, and the (expensive) real
# render only happens once you stop.
APPLY_DEBOUNCE_MS = 1500

CENTER_MODES = [("Fixed point (pick on the map below)", "fixed"),
                ("Subsolar point (follow the sun)", "subsolar"),
                ("Subsolar antipode (night side)", "antisolar"),
                ("Sublunar point (follow the moon)", "sublunar"),
                ("Sublunar antipode", "antilunar"),
                ("Strongest storm (hurricane tracker)", "storm"),
                ("Rotating (drift over time)", "rotating")]
CENTER_MODES += [(f"View from {planets_module.DISPLAY_NAMES[b]} "
                   f"(auto distance, Globe view)", f"view_{b}")
                 for b in planets_module.BODIES]

_SUN_MOON_MODES = ("subsolar", "antisolar", "sublunar", "antilunar", "storm",
                   *(f"view_{b}" for b in planets_module.BODIES))
_VIEWPOINT_MODES = tuple(f"view_{b}" for b in planets_module.BODIES)

GLOBE_DISTANCE_PRESETS = projections_module.GLOBE_DISTANCE_PRESETS


def _scrollable(inner: QWidget) -> QScrollArea:
    """Wrap a tab page so it scrolls instead of squashing its controls
    when the window is short."""
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.NoFrame)
    area.setWidget(inner)
    return area


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Earthwall")
        self.setMinimumSize(820, 640)

        self.settings = settings_module.load_settings()
        self.cities = settings_module.load_cities()
        self._worker: RenderWorker | None = None
        self._preview_worker: RenderWorker | None = None
        self._cloud_fetch_worker: CloudFetchWorker | None = None
        self._map_dl_worker: MapDownloadWorker | None = None
        self._update_queued = False
        self._preview_source: QPixmap | None = None
        self._monitors = sorted(monitors_module.enumerate_monitors(),
                                key=lambda m: (m["x"], m["y"]))
        self._selected_monitor = 0

        # Friendlier tooltips app-wide: 2 s hover to show, reading-time
        # display duration, gone on mouse move.
        self._tooltips = FriendlyToolTips(self)
        from PySide6.QtWidgets import QApplication
        QApplication.instance().installEventFilter(self._tooltips)

        self.update_timer = QTimer(self)
        self.update_timer.timeout.connect(self._on_timer_tick)

        # While auto-updates are blocked (fullscreen game, monitor off) a
        # due update is remembered and this poll - plus the display power
        # notification - resumes it within seconds of the block clearing.
        self._update_pending = False
        self._resume_timer = QTimer(self)
        self._resume_timer.setInterval(5000)
        self._resume_timer.timeout.connect(self._try_resume)

        self._power_watcher = DisplayPowerWatcher(self)
        self._power_watcher.display_changed.connect(self._on_display_power)
        self._power_watcher.register(int(self.winId()))

        self._preview_debounce = QTimer(self)
        self._preview_debounce.setSingleShot(True)
        self._preview_debounce.timeout.connect(self.trigger_preview_update)

        # Every settings change also (re)starts this: the wallpaper on the
        # desktop follows what you configure without needing Update Now.
        self._apply_debounce = QTimer(self)
        self._apply_debounce.setSingleShot(True)
        self._apply_debounce.timeout.connect(self.trigger_update)

        # Advanced Graphics duplicates several settings live; reloading
        # every widget from `self.settings` (map thumbnail included, which
        # re-decodes the full source image) on every single change would
        # make a dragged slider there stutter, so that part is debounced
        # separately from the (cheap) save+render below.
        self._advanced_graphics_ui_debounce = QTimer(self)
        self._advanced_graphics_ui_debounce.setSingleShot(True)
        self._advanced_graphics_ui_debounce.timeout.connect(
            self._refresh_ui_from_settings)

        # Keeps the "cloud data age" label current while the window is up.
        self._age_timer = QTimer(self)
        self._age_timer.timeout.connect(self._update_cloud_age_label)
        self._age_timer.start(30_000)

        self._build_ui()
        self._load_settings_into_ui()
        self._refresh_map_list()
        self._refresh_city_table()
        self._restart_timer()

        if not maps_module.list_map_sets():
            # Fresh checkout: the imagery isn't in the repo. Land the user
            # on the Maps tab where the download button lives.
            for i in range(self._tabs.count()):
                if self._tabs.tabText(i) == "Maps":
                    self._tabs.setCurrentIndex(i)
                    break
            self.status_label.setText(
                "No map images installed yet - use \"Download Built-in "
                "Maps\" on the Maps tab.")
        else:
            # Kick off a first render shortly after launch.
            QTimer.singleShot(500, self.trigger_update)

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)

        # --- Preview -----------------------------------------------------
        preview_box = QGroupBox("Preview")
        preview_layout = QVBoxLayout(preview_box)
        self.preview_label = QLabel("No preview yet - rendering…")
        self.preview_label.setAlignment(Qt.AlignCenter)
        self.preview_label.setMinimumHeight(200)
        self.preview_label.setStyleSheet("background:#111; color:#888; border-radius:6px;")
        preview_layout.addWidget(self.preview_label, stretch=1)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)  # indeterminate/"busy" animation
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(4)
        self.progress.hide()
        preview_layout.addWidget(self.progress)

        preview_btn_row = QHBoxLayout()
        self.status_label = QLabel("Not updated yet")
        self.status_label.setStyleSheet("color:#888;")
        refresh_btn = QPushButton("Update Now")
        # NOTE: connected through a lambda on purpose - clicked(bool) would
        # otherwise pass checked=False into trigger_update's
        # apply_wallpaper parameter, silently turning "Update Now" into
        # "render but never set the wallpaper".
        refresh_btn.clicked.connect(lambda: self.trigger_update())
        self.pause_btn = QPushButton("Pause Auto-Update")
        self.pause_btn.setCheckable(True)
        self.pause_btn.toggled.connect(self._on_pause_toggled)
        preview_btn_row.addWidget(self.status_label, stretch=1)
        preview_btn_row.addWidget(self.pause_btn)
        preview_btn_row.addWidget(refresh_btn)
        preview_layout.addLayout(preview_btn_row)
        root.addWidget(preview_box, stretch=1)

        # --- Tabs ----------------------------------------------------------
        tabs = self._tabs = QTabWidget()
        tabs.addTab(_scrollable(self._build_general_tab()), "General")
        tabs.addTab(_scrollable(self._build_view_tab()), "View")
        tabs.addTab(_scrollable(self._build_maps_tab()), "Maps")
        tabs.addTab(_scrollable(self._build_graphics_tab()), "Graphics")
        tabs.addTab(_scrollable(self._build_effects_tab()), "Effects")
        tabs.addTab(_scrollable(self._build_moon_tab()), "Moon")
        tabs.addTab(_scrollable(self._build_weather_tab()), "Weather")
        tabs.addTab(_scrollable(self._build_monitors_tab()), "Monitors")
        tabs.addTab(_scrollable(self._build_cities_tab()), "Cities")
        root.addWidget(tabs, stretch=2)

    def _build_general_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        form = QFormLayout()
        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(1, 180)
        self.interval_spin.setSuffix(" minutes")
        self.interval_spin.valueChanged.connect(self._on_settings_changed)
        form.addRow("Update every:", self.interval_spin)

        self.close_behavior_combo = QComboBox()
        for label, mode in [("Minimize to tray", "tray"), ("Exit Earthwall", "exit")]:
            self.close_behavior_combo.addItem(label, userData=mode)
        self.close_behavior_combo.setToolTip(
            "\"Minimize to tray\" keeps auto-updating the wallpaper in the "
            "background; \"Exit Earthwall\" quits the app entirely, so "
            "auto-updates stop until it's started again.")
        self.close_behavior_combo.currentIndexChanged.connect(self._on_settings_changed)
        form.addRow("When closing the window:", self.close_behavior_combo)
        layout.addLayout(form)

        self.autostart_check = QCheckBox("Start automatically when I log in")
        self.autostart_check.toggled.connect(self._on_autostart_toggled)
        layout.addWidget(self.autostart_check)

        layout.addStretch()
        return w

    def _build_graphics_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        res_box = QGroupBox("Wallpaper resolution")
        res_form = QFormLayout(res_box)
        self.resolution_combo = QComboBox()
        self.resolution_combo.addItems(["Auto-detect", "Custom"])
        self.resolution_combo.setToolTip(
            "Auto-detect uses your primary monitor's resolution. In span "
            "or per-monitor mode the combined size of all monitors is "
            "used instead and this setting is ignored.")
        self.resolution_combo.currentIndexChanged.connect(self._on_resolution_mode_changed)
        res_form.addRow("Resolution:", self.resolution_combo)

        res_row = QHBoxLayout()
        self.width_spin = QSpinBox()
        self.width_spin.setRange(640, 15360)
        self.width_spin.setValue(3840)
        self.height_spin = QSpinBox()
        self.height_spin.setRange(360, 8640)
        self.height_spin.setValue(2160)
        self.width_spin.valueChanged.connect(self._on_settings_changed)
        self.height_spin.valueChanged.connect(self._on_settings_changed)
        res_row.addWidget(self.width_spin)
        res_row.addWidget(QLabel("x"))
        res_row.addWidget(self.height_spin)
        res_row.addStretch()
        res_form.addRow("Custom size:", res_row)
        layout.addWidget(res_box)

        perf_box = QGroupBox("Performance")
        perf_form = QFormLayout(perf_box)
        self.priority_combo = QComboBox()
        for label, mode in [("Low - don't compete with games/apps", "low"),
                             ("Normal - finish renders faster", "normal")]:
            self.priority_combo.addItem(label, userData=mode)
        self.priority_combo.setToolTip(
            "Low runs the render thread at the lowest CPU priority, so "
            "it only uses processor time nothing else wants - renders "
            "take a little longer under load, but games and other "
            "programs keep their performance.")
        self.priority_combo.currentIndexChanged.connect(self._on_settings_changed)
        perf_form.addRow("Render CPU priority:", self.priority_combo)

        self.fullscreen_pause_check = QCheckBox(
            "Skip automatic updates while a full-screen app is running")
        self.fullscreen_pause_check.setToolTip(
            "When a game or video covers a whole monitor, scheduled "
            "wallpaper updates are skipped entirely (you can't see the "
            "wallpaper anyway). Updates resume on the next interval after "
            "the app closes; Update Now always renders.")
        self.fullscreen_pause_check.toggled.connect(self._on_settings_changed)
        perf_form.addRow(self.fullscreen_pause_check)

        self.display_off_pause_check = QCheckBox(
            "Skip automatic updates while the monitor is off, resume on wake")
        self.display_off_pause_check.setToolTip(
            "While the display sleeps there's nothing to show, so "
            "scheduled renders wait. The moment the monitor comes back on "
            "(a power notification, checked within a couple of seconds) "
            "the waiting update runs immediately so the wallpaper is "
            "current again.")
        self.display_off_pause_check.toggled.connect(self._on_settings_changed)
        perf_form.addRow(self.display_off_pause_check)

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
        self.paced_combo.currentIndexChanged.connect(self._on_settings_changed)
        perf_form.addRow("Paced auto-rendering:", self.paced_combo)

        bench_row = QHBoxLayout()
        bench_label = QLabel(
            "Anti-aliasing, projection/map/zoom/effects benchmarking, and "
            "per-step processing methods all live in one window:")
        bench_label.setStyleSheet("color:#888;")
        bench_label.setWordWrap(True)
        bench_row.addWidget(bench_label, stretch=1)
        bench_btn = QPushButton("Advanced Graphics…")
        bench_btn.clicked.connect(self._on_open_advanced_graphics)
        bench_row.addWidget(bench_btn)
        perf_form.addRow(bench_row)
        layout.addWidget(perf_box)

        layout.addStretch()
        return w

    def _refresh_ui_from_settings(self) -> None:
        self._load_settings_into_ui()
        self._refresh_map_list()

    def _on_open_advanced_graphics(self) -> None:
        def sync() -> None:
            # The dialog already wrote straight into self.settings (it's
            # the same live dict) - persist + render immediately (same as
            # every other setting change in this window), but debounce the
            # full widget refresh so dragging a slider in the dialog
            # doesn't re-decode the map thumbnail on every tick.
            settings_module.save_settings(self.settings)
            self._schedule_render()
            self._advanced_graphics_ui_debounce.start(200)
        AdvancedGraphicsDialog(self, self.settings, self.cities, sync).exec()

    def _build_view_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        proj_box = QGroupBox("Projection")
        proj_layout = QVBoxLayout(proj_box)
        proj_row = QHBoxLayout()
        proj_row.addWidget(QLabel("Project the map as:"))
        self.projection_combo = QComboBox()
        for pid, label in projections_module.display_choices():
            self.projection_combo.addItem(label, userData=pid)
        self.projection_combo.currentIndexChanged.connect(self._on_projection_changed)
        proj_row.addWidget(self.projection_combo, stretch=1)
        proj_row.addWidget(QLabel("Background:"))
        self.background_btn = QPushButton()
        self.background_btn.setFixedSize(48, 24)
        self.background_btn.setToolTip(
            "Fill colour around non-rectangular projections (globe, ellipses).")
        self.background_btn.clicked.connect(self._on_pick_background)
        proj_row.addWidget(self.background_btn)
        proj_layout.addLayout(proj_row)

        zoom_row = QHBoxLayout()
        zoom_row.addWidget(QLabel("Zoom:"))
        self.zoom_slider = QSlider(Qt.Horizontal)
        self.zoom_slider.setRange(int(projections_module.ZOOM_MIN * 100),
                                  int(projections_module.ZOOM_MAX * 100))
        self.zoom_slider.setToolTip(
            "Works with every projection: zooms in around the view center "
            "below. On the globe it moves the camera closer.")
        self.zoom_slider.valueChanged.connect(self._on_zoom_changed)
        zoom_row.addWidget(self.zoom_slider, stretch=1)
        self.zoom_value_label = QLabel("1.0x")
        self.zoom_value_label.setMinimumWidth(40)
        zoom_row.addWidget(self.zoom_value_label)
        zoom_reset_btn = QPushButton("Reset")
        zoom_reset_btn.clicked.connect(lambda: self.zoom_slider.setValue(100))
        zoom_row.addWidget(zoom_reset_btn)
        proj_layout.addLayout(zoom_row)

        self.fill_check = QCheckBox(
            "Extend the map to the screen edges - the projection continues "
            "past ±180° and over the poles until it fills the monitor")
        self.fill_check.setToolTip(
            "Van der Grinten, Mollweide… normally leave letterbox "
            "background around their outline; this keeps the map at its "
            "normal size and continues the world (wrapping around) into "
            "that space instead. The globe keeps its background - there's "
            "nothing beyond its edge to show.")
        self.fill_check.toggled.connect(self._on_fill_toggled)
        proj_layout.addWidget(self.fill_check)

        poles_row = QHBoxLayout()
        poles_row.addSpacing(22)
        self.fill_poles_check = QCheckBox(
            "Also continue past the poles (uncheck to only repeat east-west "
            "and keep the background above/below)")
        self.fill_poles_check.setToolTip(
            "The over-the-pole continuation can look strange on some "
            "projections; unchecked, the world only wraps around the "
            "±180° meridian.")
        self.fill_poles_check.toggled.connect(self._on_settings_changed)
        poles_row.addWidget(self.fill_poles_check)
        proj_layout.addLayout(poles_row)

        dist_row = QHBoxLayout()
        dist_row.addWidget(QLabel("Globe view distance:"))
        self.globe_distance_combo = QComboBox()
        for label, km in GLOBE_DISTANCE_PRESETS:
            self.globe_distance_combo.addItem(label, userData=km)
        self.globe_distance_combo.setToolTip(
            "Globe only. Orthographic is the classic view from infinitely "
            "far away. A real viewing distance shows less of the sphere "
            "the closer it is - low orbit is a tight zoomed-in cap; the "
            "Moon is nearly a full hemisphere already; the Sun/Mars are "
            "indistinguishable from orthographic (Earth's radius is "
            "negligible at interplanetary range). Zoom 1.0 always fits the "
            "screen the same regardless of distance.")
        self.globe_distance_combo.currentIndexChanged.connect(self._on_globe_distance_changed)
        dist_row.addWidget(self.globe_distance_combo, stretch=1)
        self.globe_distance_spin = QDoubleSpinBox()
        self.globe_distance_spin.setRange(1.0, 1_000_000_000.0)
        self.globe_distance_spin.setDecimals(0)
        self.globe_distance_spin.setSuffix(" km")
        self.globe_distance_spin.valueChanged.connect(self._on_settings_changed)
        dist_row.addWidget(self.globe_distance_spin)
        proj_layout.addLayout(dist_row)
        layout.addWidget(proj_box)

        center_box = QGroupBox("View center")
        center_layout = QVBoxLayout(center_box)

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("Center on:"))
        self.center_mode_combo = QComboBox()
        for label, mode in CENTER_MODES:
            self.center_mode_combo.addItem(label, userData=mode)
        self.center_mode_combo.currentIndexChanged.connect(self._on_center_mode_changed)
        mode_row.addWidget(self.center_mode_combo, stretch=1)
        self.rotation_speed_label = QLabel("Speed:")
        mode_row.addWidget(self.rotation_speed_label)
        self.rotation_speed_spin = QDoubleSpinBox()
        self.rotation_speed_spin.setRange(0.05, 60.0)
        self.rotation_speed_spin.setSingleStep(0.25)
        self.rotation_speed_spin.setSuffix(" °/min")
        self.rotation_speed_spin.setToolTip(
            "How fast the view drifts. The map only advances when it re-renders, "
            "so lower the update interval (General tab) for smoother motion.")
        self.rotation_speed_spin.valueChanged.connect(self._on_settings_changed)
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
        self.lat_mode_combo.currentIndexChanged.connect(self._on_center_mode_changed)
        lat_mode_row.addWidget(self.lat_mode_combo, stretch=1)
        center_layout.addLayout(lat_mode_row)

        self.straight_equator_check = QCheckBox(
            "Don't curve the equator - slide the view up/down to the "
            "latitude instead of tilting the globe")
        self.straight_equator_check.setToolTip(
            "Tilting rotates the whole sphere, which bends the equator as "
            "the viewpoint leaves it. This keeps the normal equatorial "
            "view (equator stays a straight horizontal line) and just "
            "pans the camera up or down to center the latitude.")
        self.straight_equator_check.toggled.connect(self._on_settings_changed)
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
        self.center_lon_spin.valueChanged.connect(self._on_center_coord_changed)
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
        self.center_lat_spin.valueChanged.connect(self._on_center_coord_changed)
        lat_row.addWidget(self.center_lat_slider)
        lat_row.addWidget(self.center_lat_spin)
        center_layout.addLayout(lat_row)

        presets_row = QHBoxLayout()
        self._center_preset_buttons = []
        for label, lon, lat in [("Americas", -90, None),
                                 ("Atlantic (default)", 0, None),
                                 ("Asia", 100, None),
                                 ("Pacific", 150, None),
                                 ("North Pole", None, 90),
                                 ("Equator", None, 0),
                                 ("South Pole", None, -90)]:
            btn = QPushButton(label)
            btn.clicked.connect(lambda _=False, lo=lon, la=lat: self._apply_center_preset(lo, la))
            presets_row.addWidget(btn)
            self._center_preset_buttons.append(btn)
        center_layout.addLayout(presets_row)

        layout.addWidget(center_box)
        layout.addStretch()
        return w

    def _build_maps_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        layout.addWidget(QLabel("Choose which world map image to render:"))
        self.map_list = QListWidget()
        self.map_list.currentItemChanged.connect(self._on_map_selected)
        layout.addWidget(self.map_list)

        map_btn_row = QHBoxLayout()
        import_btn = QPushButton("Import New Map…")
        import_btn.clicked.connect(self._on_import_map)
        self.delete_map_btn = QPushButton("Delete Selected")
        self.delete_map_btn.clicked.connect(self._on_delete_map)
        map_btn_row.addWidget(import_btn)
        map_btn_row.addWidget(self.delete_map_btn)
        map_btn_row.addStretch()
        layout.addLayout(map_btn_row)

        dl_box = QGroupBox("Built-in map downloads")
        dl_layout = QVBoxLayout(dl_box)
        note = QLabel(
            "The built-in imagery isn't shipped with the app - it's "
            "downloaded once from its sources: NASA Blue Marble / Black "
            "Marble (public domain) and Solar System Scope (CC BY 4.0).")
        note.setWordWrap(True)
        note.setStyleSheet("color:#888;")
        dl_layout.addWidget(note)

        dl_row = QHBoxLayout()
        self.map_dl_status = QLabel("")
        self.map_dl_status.setStyleSheet("color:#888;")
        dl_row.addWidget(self.map_dl_status, stretch=1)
        self.map_dl_btn = QPushButton(
            f"Download Built-in Maps (~{map_downloader.APPROX_TOTAL_MB} MB)")
        self.map_dl_btn.setToolTip(
            "Fetches the four seasonal NASA Blue Marble day maps at "
            "10800x5400, the Black Marble 2016 night lights, and the "
            "stylized map. Already-installed sets are skipped, so this "
            "only downloads what's missing.")
        self.map_dl_btn.clicked.connect(self._on_download_maps)
        dl_row.addWidget(self.map_dl_btn)
        dl_layout.addLayout(dl_row)
        layout.addWidget(dl_box)

        self._refresh_map_download_status()
        return w

    def _build_effects_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        stars_box = QGroupBox("Star field")
        stars_form = QFormLayout(stars_box)
        self.stars_check = QCheckBox(
            "Fill the space around the map with stars")
        self.stars_check.setToolTip(
            "Globe and other non-rectangular projections; replaces the "
            "plain background colour.")
        self.stars_check.toggled.connect(self._on_settings_changed)
        stars_form.addRow(self.stars_check)
        self.star_density_slider = QSlider(Qt.Horizontal)
        self.star_density_slider.setRange(10, 300)  # 0.1x - 3.0x
        self.star_density_slider.valueChanged.connect(self._on_settings_changed)
        stars_form.addRow("Star density:", self.star_density_slider)
        layout.addWidget(stars_box)

        glow_box = QGroupBox("Atmosphere")
        glow_form = QFormLayout(glow_box)
        self.glow_check = QCheckBox(
            "Warm twilight glow along the day/night terminator")
        self.glow_check.toggled.connect(self._on_settings_changed)
        glow_form.addRow(self.glow_check)
        self.atmosphere_check = QCheckBox(
            "Sunlit atmosphere glow around the globe's edge (Globe only)")
        self.atmosphere_check.toggled.connect(self._on_atmosphere_toggled)
        glow_form.addRow(self.atmosphere_check)
        self.atmosphere_intensity_label = QLabel("Glow amount:")
        self.atmosphere_intensity_slider = QSlider(Qt.Horizontal)
        self.atmosphere_intensity_slider.setRange(10, 200)  # 0.1x - 2.0x
        self.atmosphere_intensity_slider.valueChanged.connect(self._on_settings_changed)
        glow_form.addRow(self.atmosphere_intensity_label,
                         self.atmosphere_intensity_slider)
        layout.addWidget(glow_box)

        night_box = QGroupBox("Night side")
        night_form = QFormLayout(night_box)
        self.night_cloud_darken_slider = QSlider(Qt.Horizontal)
        self.night_cloud_darken_slider.setRange(0, 100)
        self.night_cloud_darken_slider.valueChanged.connect(self._on_settings_changed)
        night_form.addRow("Darken clouds at night:", self.night_cloud_darken_slider)
        self.night_light_slider = QSlider(Qt.Horizontal)
        self.night_light_slider.setRange(10, 100)  # 0.1x - 1.0x
        self.night_light_slider.valueChanged.connect(self._on_settings_changed)
        night_form.addRow("City light brightness:", self.night_light_slider)
        self.shadow_slider = QSlider(Qt.Horizontal)
        self.shadow_slider.setRange(0, 35)  # day-map floor 0.00 - 0.35
        self.shadow_slider.setToolTip(
            "How visible the Earth's surface stays inside its own shadow: "
            "left = pitch-black night side (city lights only), right = "
            "the shadowed land/ocean shows faintly, like a moonlit photo.")
        self.shadow_slider.valueChanged.connect(self._on_settings_changed)
        night_form.addRow("Shadow brightness:", self.shadow_slider)
        layout.addWidget(night_box)

        markers_box = QGroupBox("Sun marker")
        markers_layout = QVBoxLayout(markers_box)
        self.sun_marker_check = QCheckBox(
            "Show an icon directly below the sun (subsolar point)")
        self.sun_marker_check.toggled.connect(self._on_settings_changed)
        markers_layout.addWidget(self.sun_marker_check)
        layout.addWidget(markers_box)

        layout.addStretch()
        return w

    def _build_moon_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        moon_box = QGroupBox("Moon phase icon")
        moon_form = QFormLayout(moon_box)
        self.moon_check = QCheckBox(
            "Show the current moon phase in a corner of the wallpaper")
        self.moon_check.toggled.connect(self._on_settings_changed)
        moon_form.addRow(self.moon_check)
        self.moon_pos_combo = QComboBox()
        for label, pos in [("Top right", "top_right"), ("Top left", "top_left"),
                            ("Bottom right", "bottom_right"),
                            ("Bottom left", "bottom_left")]:
            self.moon_pos_combo.addItem(label, userData=pos)
        self.moon_pos_combo.currentIndexChanged.connect(self._on_settings_changed)
        moon_form.addRow("Corner:", self.moon_pos_combo)
        layout.addWidget(moon_box)

        moon_glow_box = QGroupBox("Moonlight on the night side")
        moon_glow_form = QFormLayout(moon_glow_box)
        moon_glow_form.addRow(QLabel(
            "Lights the part of the night side the Moon is currently "
            "shining on (0 = off)."))
        self.moon_glow_slider = QSlider(Qt.Horizontal)
        self.moon_glow_slider.setRange(0, 200)  # 0x - 2.0x
        self.moon_glow_slider.valueChanged.connect(self._on_settings_changed)
        moon_glow_form.addRow("Glow amount:", self.moon_glow_slider)
        layout.addWidget(moon_glow_box)

        marker_box = QGroupBox("Moon ground marker")
        marker_layout = QVBoxLayout(marker_box)
        self.moon_marker_check = QCheckBox(
            "Show an icon directly below the moon (sublunar point)")
        self.moon_marker_check.toggled.connect(self._on_settings_changed)
        marker_layout.addWidget(self.moon_marker_check)
        layout.addWidget(marker_box)

        layout.addStretch()
        return w

    def _build_weather_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        clouds_box = QGroupBox("Live clouds")
        clouds_form = QFormLayout(clouds_box)
        self.clouds_check = QCheckBox(
            "Overlay near-real-time cloud cover (needs internet)")
        self.clouds_check.toggled.connect(self._on_settings_changed)
        clouds_form.addRow(self.clouds_check)
        self.cloud_opacity_slider = QSlider(Qt.Horizontal)
        self.cloud_opacity_slider.setRange(0, 100)
        self.cloud_opacity_slider.valueChanged.connect(self._on_settings_changed)
        clouds_form.addRow("Cloud opacity:", self.cloud_opacity_slider)
        self.cloud_refresh_combo = QComboBox()
        for label, minutes in [("Every 15 minutes", 15), ("Every 30 minutes", 30),
                                ("Every hour", 60), ("Every 2 hours", 120),
                                ("Every 3 hours (source rate)", 180),
                                ("Every 6 hours", 360)]:
            self.cloud_refresh_combo.addItem(label, userData=minutes)
        self.cloud_refresh_combo.setToolTip(
            "How old the cached cloud data may get before a render "
            "re-downloads it. The source imagery itself refreshes about "
            "every 3 hours, so shorter intervals mainly pick a fresh "
            "update up sooner.")
        self.cloud_refresh_combo.currentIndexChanged.connect(self._on_settings_changed)
        clouds_form.addRow("Check for new clouds:", self.cloud_refresh_combo)
        age_row = QHBoxLayout()
        self.cloud_age_label = QLabel("Cloud data: not downloaded yet")
        self.cloud_age_label.setStyleSheet("color:#888;")
        self.cloud_age_label.setToolTip(
            "The source imagery is composited from EUMETSAT satellite "
            "data and refreshes roughly every 3 hours.")
        age_row.addWidget(self.cloud_age_label, stretch=1)
        self.cloud_fetch_btn = QPushButton("Download Clouds Now")
        self.cloud_fetch_btn.setToolTip(
            "Re-download the cloud layer immediately instead of waiting "
            "for the next scheduled refresh.")
        self.cloud_fetch_btn.clicked.connect(self._on_fetch_clouds_now)
        age_row.addWidget(self.cloud_fetch_btn)
        clouds_form.addRow(age_row)
        layout.addWidget(clouds_box)

        storm_box = QGroupBox("Hurricane tracker")
        storm_layout = QVBoxLayout(storm_box)
        self.hurricanes_check = QCheckBox(
            "Mark active tropical cyclones (name, class, wind speed)")
        self.hurricanes_check.toggled.connect(self._on_settings_changed)
        storm_layout.addWidget(self.hurricanes_check)
        hint = QLabel(
            "Data: NOAA National Hurricane Center (Atlantic + East/Central "
            "Pacific). To follow a storm, set View → Center on → "
            "\"Strongest storm\".")
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#888;")
        storm_layout.addWidget(hint)
        layout.addWidget(storm_box)

        quake_box = QGroupBox("Earthquakes")
        quake_form = QFormLayout(quake_box)
        self.quakes_check = QCheckBox(
            "Mark recent earthquakes (dot size scales with magnitude)")
        self.quakes_check.toggled.connect(self._on_settings_changed)
        quake_form.addRow(self.quakes_check)
        self.quake_mag_spin = QDoubleSpinBox()
        self.quake_mag_spin.setRange(1.0, 9.0)
        self.quake_mag_spin.setSingleStep(0.5)
        self.quake_mag_spin.setPrefix("M ")
        self.quake_mag_spin.valueChanged.connect(self._on_settings_changed)
        quake_form.addRow("Minimum magnitude:", self.quake_mag_spin)
        self.quake_period_combo = QComboBox()
        for label, period in [("Past hour", "hour"), ("Past day", "day"),
                               ("Past week", "week")]:
            self.quake_period_combo.addItem(label, userData=period)
        self.quake_period_combo.currentIndexChanged.connect(self._on_settings_changed)
        quake_form.addRow("Time window:", self.quake_period_combo)
        quake_hint = QLabel("Data: USGS real-time earthquake feed.")
        quake_hint.setStyleSheet("color:#888;")
        quake_form.addRow(quake_hint)
        layout.addWidget(quake_box)

        layout.addStretch()
        return w

    def _build_monitors_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("Multi-monitor mode:"))
        self.monitor_mode_combo = QComboBox()
        for label, mode in [
            ("Same wallpaper on every monitor", "off"),
            ("Span one view across all monitors", "span"),
            ("Different view on each monitor", "per_monitor"),
        ]:
            self.monitor_mode_combo.addItem(label, userData=mode)
        self.monitor_mode_combo.setToolTip(
            "Span renders one image covering every monitor combined - the "
            "center of the combined layout is the view center. Per-monitor "
            "gives each screen its own projection and view point, composed "
            "into one spanned image behind the scenes. Both need "
            "Windows or GNOME/Cinnamon.")
        self.monitor_mode_combo.currentIndexChanged.connect(self._on_monitor_mode_changed)
        mode_row.addWidget(self.monitor_mode_combo, stretch=1)
        layout.addLayout(mode_row)

        self.monitor_layout_widget = MonitorLayoutWidget()
        self.monitor_layout_widget.set_monitors(self._monitors)
        self.monitor_layout_widget.monitor_selected.connect(self._on_monitor_selected)
        layout.addWidget(self.monitor_layout_widget)

        self.monitor_view_box = QGroupBox("Selected monitor's view")
        mv_layout = QVBoxLayout(self.monitor_view_box)

        self.mon_info_label = QLabel("")
        self.mon_info_label.setStyleSheet("color:#888;")
        mv_layout.addWidget(self.mon_info_label)

        self.mon_customize_check = QCheckBox(
            "Give this monitor its own view (otherwise it uses the View tab's settings)")
        self.mon_customize_check.toggled.connect(self._on_monitor_view_changed)
        mv_layout.addWidget(self.mon_customize_check)

        mv_form = QFormLayout()
        self.mon_projection_combo = QComboBox()
        for pid, label in projections_module.display_choices():
            self.mon_projection_combo.addItem(label, userData=pid)
        self.mon_projection_combo.currentIndexChanged.connect(self._on_monitor_view_changed)
        mv_form.addRow("Projection:", self.mon_projection_combo)

        self.mon_center_mode_combo = QComboBox()
        for label, mode in CENTER_MODES:
            self.mon_center_mode_combo.addItem(label.split(" (")[0], userData=mode)
        self.mon_center_mode_combo.currentIndexChanged.connect(self._on_monitor_view_changed)
        mv_form.addRow("Center on:", self.mon_center_mode_combo)

        coord_row = QHBoxLayout()
        self.mon_lon_spin = QSpinBox()
        self.mon_lon_spin.setRange(-180, 180)
        self.mon_lon_spin.setSuffix("° lon")
        self.mon_lon_spin.valueChanged.connect(self._on_monitor_view_changed)
        self.mon_lat_spin = QSpinBox()
        self.mon_lat_spin.setRange(-90, 90)
        self.mon_lat_spin.setSuffix("° lat")
        self.mon_lat_spin.valueChanged.connect(self._on_monitor_view_changed)
        coord_row.addWidget(self.mon_lon_spin)
        coord_row.addWidget(self.mon_lat_spin)
        coord_row.addStretch()
        mv_form.addRow("Fixed center:", coord_row)

        zoom_row = QHBoxLayout()
        self.mon_zoom_slider = QSlider(Qt.Horizontal)
        self.mon_zoom_slider.setRange(int(projections_module.ZOOM_MIN * 100),
                                      int(projections_module.ZOOM_MAX * 100))
        self.mon_zoom_slider.valueChanged.connect(self._on_monitor_view_changed)
        self.mon_zoom_label = QLabel("1.0x")
        self.mon_zoom_label.setMinimumWidth(40)
        zoom_row.addWidget(self.mon_zoom_slider)
        zoom_row.addWidget(self.mon_zoom_label)
        mv_form.addRow("Zoom:", zoom_row)

        self.mon_fill_check = QCheckBox(
            "Extend the map to this monitor's edges (no background)")
        self.mon_fill_check.toggled.connect(self._on_monitor_view_changed)
        mv_form.addRow(self.mon_fill_check)
        self.mon_fill_poles_check = QCheckBox("Also continue past the poles")
        self.mon_fill_poles_check.toggled.connect(self._on_monitor_view_changed)
        mv_form.addRow(self.mon_fill_poles_check)
        self.mon_straight_eq_check = QCheckBox(
            "Don't curve the equator (pan instead of tilt)")
        self.mon_straight_eq_check.toggled.connect(self._on_monitor_view_changed)
        mv_form.addRow(self.mon_straight_eq_check)
        mv_layout.addLayout(mv_form)

        layout.addWidget(self.monitor_view_box)
        layout.addStretch()
        return w

    def _build_cities_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        layout.addWidget(QLabel(
            "Cities shown as markers on the map, each with their current local time."
        ))

        self.city_table = QTableWidget(0, 4)
        self.city_table.setHorizontalHeaderLabels(["Name", "Timezone", "Coordinates", "Colour"])
        self.city_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.city_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.city_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.city_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.city_table.itemDoubleClicked.connect(lambda _: self._on_edit_city())
        layout.addWidget(self.city_table)

        btn_row = QHBoxLayout()
        add_btn = QPushButton("Add City…")
        add_btn.clicked.connect(self._on_add_city)
        edit_btn = QPushButton("Edit Selected…")
        edit_btn.clicked.connect(self._on_edit_city)
        remove_btn = QPushButton("Remove Selected")
        remove_btn.clicked.connect(self._on_remove_city)
        btn_row.addWidget(add_btn)
        btn_row.addWidget(edit_btn)
        btn_row.addWidget(remove_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        label_box = QGroupBox("Marker labels")
        label_row = QHBoxLayout(label_box)
        self.marker_name_check = QCheckBox("Show city name")
        self.marker_name_check.toggled.connect(self._on_settings_changed)
        label_row.addWidget(self.marker_name_check)
        self.marker_time_check = QCheckBox("Show local time")
        self.marker_time_check.toggled.connect(self._on_settings_changed)
        label_row.addWidget(self.marker_time_check)
        label_row.addSpacing(16)
        label_row.addWidget(QLabel("Time format:"))
        self.marker_format_combo = QComboBox()
        for label, fmt in [("24-hour (14:30)", "24h"), ("AM/PM (2:30 PM)", "12h")]:
            self.marker_format_combo.addItem(label, userData=fmt)
        self.marker_format_combo.currentIndexChanged.connect(self._on_settings_changed)
        label_row.addWidget(self.marker_format_combo)
        label_row.addStretch()
        hint = QLabel("Turn both off to show just the coloured dot.")
        hint.setStyleSheet("color:#888;")
        label_row.addWidget(hint)
        layout.addWidget(label_box)

        return w

    # ------------------------------------------------------ settings <-> UI
    def _load_settings_into_ui(self) -> None:
        s = self.settings
        self.interval_spin.blockSignals(True)
        self.interval_spin.setValue(max(1, s["interval_seconds"] // 60))
        self.interval_spin.blockSignals(False)

        # Block signals on everything while loading: a setValue/setChecked
        # here would otherwise fire _on_settings_changed, which writes the
        # (still-default) widget values back over the freshly loaded
        # settings - the classic "my settings reset every launch" bug.
        for widget in (self.resolution_combo, self.width_spin, self.height_spin):
            widget.blockSignals(True)
        if s["resolution"] == "auto":
            self.resolution_combo.setCurrentIndex(0)
        else:
            self.resolution_combo.setCurrentIndex(1)
            self.width_spin.setValue(s["resolution"][0])
            self.height_spin.setValue(s["resolution"][1])
        for widget in (self.resolution_combo, self.width_spin, self.height_spin):
            widget.blockSignals(False)

        self.autostart_check.blockSignals(True)
        self.autostart_check.setChecked(autostart.is_enabled())
        self.autostart_check.blockSignals(False)

        self.clouds_check.blockSignals(True)
        self.clouds_check.setChecked(s["live_clouds"])
        self.clouds_check.blockSignals(False)
        self.cloud_opacity_slider.blockSignals(True)
        self.cloud_opacity_slider.setValue(int(s["cloud_opacity"] * 100))
        self.cloud_opacity_slider.blockSignals(False)

        for spin, slider, value in [
            (self.center_lon_spin, self.center_lon_slider, int(s["center_lon"])),
            (self.center_lat_spin, self.center_lat_slider, int(s.get("center_lat", 0.0))),
        ]:
            spin.blockSignals(True)
            slider.blockSignals(True)
            spin.setValue(value)
            slider.setValue(value)
            spin.blockSignals(False)
            slider.blockSignals(False)

        for combo, key, default in [
            (self.projection_combo, "projection", "equirectangular"),
            (self.center_mode_combo, "center_mode", "fixed"),
            (self.close_behavior_combo, "close_behavior", "tray"),
            (self.moon_pos_combo, "moon_position", "top_right"),
            (self.quake_period_combo, "earthquake_period", "day"),
            (self.monitor_mode_combo, "multi_monitor_mode", "off"),
            (self.lat_mode_combo, "center_lat_mode", "object"),
            (self.priority_combo, "render_priority", "low"),
            (self.cloud_refresh_combo, "cloud_refresh_minutes", 180),
            (self.marker_format_combo, "marker_time_format", "24h"),
            (self.paced_combo, "paced_render_seconds", 0),
        ]:
            combo.blockSignals(True)
            idx = combo.findData(s.get(key, default))
            combo.setCurrentIndex(max(0, idx))
            combo.blockSignals(False)

        for widget, value in [
            (self.straight_equator_check, s.get("center_straight_equator", False)),
            (self.fill_check, s.get("view_fill", False)),
            (self.fill_poles_check, s.get("view_fill_poles", True)),
            (self.moon_check, s.get("show_moon_phase", False)),
            (self.stars_check, s.get("show_stars", False)),
            (self.glow_check, s.get("twilight_glow", False)),
            (self.atmosphere_check, s.get("atmosphere_glow", False)),
            (self.sun_marker_check, s.get("show_sun_marker", False)),
            (self.moon_marker_check, s.get("show_moon_marker", False)),
            (self.hurricanes_check, s.get("show_hurricanes", False)),
            (self.quakes_check, s.get("show_earthquakes", False)),
            (self.fullscreen_pause_check, s.get("pause_when_fullscreen", True)),
            (self.display_off_pause_check, s.get("pause_when_display_off", True)),
            (self.marker_name_check, s.get("marker_show_name", True)),
            (self.marker_time_check, s.get("marker_show_time", True)),
        ]:
            widget.blockSignals(True)
            widget.setChecked(value)
            widget.blockSignals(False)

        for slider, key, default in [
            (self.atmosphere_intensity_slider, "atmosphere_glow_intensity", 1.0),
            (self.night_cloud_darken_slider, "night_cloud_darken", 0.55),
            (self.night_light_slider, "night_light_brightness", 1.0),
            (self.moon_glow_slider, "moon_glow_intensity", 0.0),
            (self.star_density_slider, "star_density", 1.0),
            (self.zoom_slider, "view_zoom", 1.0),
            (self.shadow_slider, "shadow_brightness", 0.12),
        ]:
            slider.blockSignals(True)
            slider.setValue(int(s.get(key, default) * 100))
            slider.blockSignals(False)
        self._update_zoom_label()

        dist_km = float(s.get("globe_view_distance_km", 0.0))
        self.globe_distance_combo.blockSignals(True)
        self.globe_distance_spin.blockSignals(True)
        idx = self.globe_distance_combo.findData(dist_km)
        if idx >= 0:
            self.globe_distance_combo.setCurrentIndex(idx)
            self.globe_distance_spin.setValue(dist_km)
        else:
            custom_idx = self.globe_distance_combo.findData("custom")
            self.globe_distance_combo.setCurrentIndex(custom_idx)
            self.globe_distance_spin.setValue(dist_km)
        self.globe_distance_spin.setEnabled(
            self.globe_distance_combo.currentData() == "custom")
        self.globe_distance_combo.blockSignals(False)
        self.globe_distance_spin.blockSignals(False)

        self.quake_mag_spin.blockSignals(True)
        self.quake_mag_spin.setValue(s.get("earthquake_min_mag", 4.5))
        self.quake_mag_spin.blockSignals(False)

        self.rotation_speed_spin.blockSignals(True)
        self.rotation_speed_spin.setValue(s.get("rotation_speed_deg_per_min", 1.0))
        self.rotation_speed_spin.blockSignals(False)

        self.map_pick.set_center(s["center_lon"], s.get("center_lat", 0.0))
        self._refresh_map_pick_image()
        self._load_monitor_view_into_ui()
        self._update_cloud_age_label()

        self._update_dependent_controls()
        self._update_background_swatch()

        self.pause_btn.blockSignals(True)
        self.pause_btn.setChecked(s["paused"])
        self.pause_btn.setText("Resume Auto-Update" if s["paused"] else "Pause Auto-Update")
        self.pause_btn.blockSignals(False)

    def _current_resolution(self) -> tuple[int, int]:
        if self.settings.get("multi_monitor_mode") in ("span", "per_monitor"):
            _, _, w, h = monitors_module.virtual_desktop_bounds()
            return w, h
        if self.resolution_combo.currentIndex() == 0:
            return monitors_module.primary_resolution()
        return self.width_spin.value(), self.height_spin.value()

    def _on_settings_changed(self, *_args) -> None:
        self.settings["interval_seconds"] = self.interval_spin.value() * 60
        if self.resolution_combo.currentIndex() == 0:
            self.settings["resolution"] = "auto"
        else:
            self.settings["resolution"] = [self.width_spin.value(), self.height_spin.value()]
        self.settings["live_clouds"] = self.clouds_check.isChecked()
        self.settings["cloud_opacity"] = self.cloud_opacity_slider.value() / 100
        self.settings["center_lon"] = float(self.center_lon_spin.value())
        self.settings["center_lat"] = float(self.center_lat_spin.value())
        self.settings["center_lat_mode"] = self.lat_mode_combo.currentData()
        self.settings["center_straight_equator"] = self.straight_equator_check.isChecked()
        self.settings["projection"] = self.projection_combo.currentData()
        self.settings["center_mode"] = self.center_mode_combo.currentData()
        self.settings["view_fill"] = self.fill_check.isChecked()
        self.settings["view_fill_poles"] = self.fill_poles_check.isChecked()
        dist = self.globe_distance_combo.currentData()
        self.settings["globe_view_distance_km"] = (
            float(self.globe_distance_spin.value()) if dist == "custom"
            else float(dist))
        self.settings["multi_monitor_mode"] = self.monitor_mode_combo.currentData()
        self.settings["show_moon_phase"] = self.moon_check.isChecked()
        self.settings["moon_position"] = self.moon_pos_combo.currentData()
        self.settings["show_stars"] = self.stars_check.isChecked()
        self.settings["star_density"] = self.star_density_slider.value() / 100
        self.settings["twilight_glow"] = self.glow_check.isChecked()
        self.settings["view_zoom"] = self.zoom_slider.value() / 100
        self.settings["rotation_speed_deg_per_min"] = self.rotation_speed_spin.value()
        self.settings["atmosphere_glow"] = self.atmosphere_check.isChecked()
        self.settings["atmosphere_glow_intensity"] = self.atmosphere_intensity_slider.value() / 100
        self.settings["night_cloud_darken"] = self.night_cloud_darken_slider.value() / 100
        self.settings["night_light_brightness"] = self.night_light_slider.value() / 100
        self.settings["moon_glow_intensity"] = self.moon_glow_slider.value() / 100
        self.settings["show_sun_marker"] = self.sun_marker_check.isChecked()
        self.settings["show_moon_marker"] = self.moon_marker_check.isChecked()
        self.settings["show_hurricanes"] = self.hurricanes_check.isChecked()
        self.settings["show_earthquakes"] = self.quakes_check.isChecked()
        self.settings["earthquake_min_mag"] = self.quake_mag_spin.value()
        self.settings["earthquake_period"] = self.quake_period_combo.currentData()
        self.settings["close_behavior"] = self.close_behavior_combo.currentData()
        self.settings["render_priority"] = self.priority_combo.currentData()
        self.settings["pause_when_fullscreen"] = self.fullscreen_pause_check.isChecked()
        self.settings["pause_when_display_off"] = self.display_off_pause_check.isChecked()
        self.settings["paced_render_seconds"] = self.paced_combo.currentData()
        self.settings["cloud_refresh_minutes"] = self.cloud_refresh_combo.currentData()
        self.settings["shadow_brightness"] = self.shadow_slider.value() / 100
        self.settings["marker_time_format"] = self.marker_format_combo.currentData()
        self.settings["marker_show_name"] = self.marker_name_check.isChecked()
        self.settings["marker_show_time"] = self.marker_time_check.isChecked()
        settings_module.save_settings(self.settings)
        self._restart_timer()
        self._schedule_render()

    def _update_dependent_controls(self) -> None:
        """Enable/disable controls whose relevance depends on other
        settings: the view-center coordinate controls, rotation speed,
        the follow-latitude toggle, atmosphere glow, the resolution picker
        (overridden by span/per-monitor modes), and the per-monitor view
        editor."""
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

        self.fill_poles_check.setEnabled(self.fill_check.isChecked())

        is_globe = self.projection_combo.currentData() in (
            "globe", "globe_antipode", "random")
        self.atmosphere_check.setEnabled(is_globe)
        atmosphere_on = is_globe and self.atmosphere_check.isChecked()
        for widget in (self.atmosphere_intensity_label, self.atmosphere_intensity_slider):
            widget.setEnabled(atmosphere_on)

        is_auto_viewpoint = mode in _VIEWPOINT_MODES
        self.globe_distance_combo.setEnabled(is_globe and not is_auto_viewpoint)
        self.globe_distance_spin.setEnabled(
            is_globe and not is_auto_viewpoint
            and self.globe_distance_combo.currentData() == "custom")
        if is_auto_viewpoint:
            body = mode[len("view_"):]
            lat, lon, dist_km = planets_module.viewpoint(body)
            au = dist_km / planets_module.AU_KM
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

        multi = self.monitor_mode_combo.currentData()
        self.resolution_combo.setEnabled(multi == "off")
        custom = self.resolution_combo.currentIndex() == 1 and multi == "off"
        self.width_spin.setEnabled(custom)
        self.height_spin.setEnabled(custom)

        per_monitor = multi == "per_monitor"
        self.monitor_view_box.setEnabled(per_monitor)
        self.monitor_layout_widget.set_selectable(per_monitor)
        customized = self.mon_customize_check.isChecked()
        for widget in (self.mon_projection_combo, self.mon_center_mode_combo,
                        self.mon_lon_spin, self.mon_lat_spin,
                        self.mon_zoom_slider, self.mon_zoom_label,
                        self.mon_fill_check, self.mon_fill_poles_check,
                        self.mon_straight_eq_check):
            widget.setEnabled(per_monitor and customized)
        if per_monitor and customized:
            mon_fixed = self.mon_center_mode_combo.currentData() == "fixed"
            self.mon_lon_spin.setEnabled(mon_fixed)
            self.mon_lat_spin.setEnabled(True)
            self.mon_fill_poles_check.setEnabled(self.mon_fill_check.isChecked())

    def _on_resolution_mode_changed(self) -> None:
        self._update_dependent_controls()
        self._on_settings_changed()

    def _on_projection_changed(self, *_args) -> None:
        self._update_dependent_controls()
        self._on_settings_changed()

    def _on_atmosphere_toggled(self, *_args) -> None:
        self._update_dependent_controls()
        self._on_settings_changed()

    def _on_center_mode_changed(self, *_args) -> None:
        self._update_dependent_controls()
        self._on_settings_changed()

    def _on_fill_toggled(self, *_args) -> None:
        self._update_dependent_controls()
        self._on_settings_changed()

    def _on_globe_distance_changed(self, *_args) -> None:
        is_custom = self.globe_distance_combo.currentData() == "custom"
        self.globe_distance_spin.setEnabled(is_custom)
        self._on_settings_changed()

    def _on_fetch_clouds_now(self) -> None:
        if self._cloud_fetch_worker is not None and self._cloud_fetch_worker.isRunning():
            return
        self.cloud_fetch_btn.setEnabled(False)
        self.cloud_age_label.setText("Cloud data: downloading…")
        self._cloud_fetch_worker = CloudFetchWorker()
        self._cloud_fetch_worker.finished_fetch.connect(self._on_clouds_fetched)
        self._cloud_fetch_worker.finished.connect(self._cloud_fetch_worker.deleteLater)
        self._cloud_fetch_worker.finished.connect(
            lambda: setattr(self, "_cloud_fetch_worker", None))
        self._cloud_fetch_worker.start()

    def _on_clouds_fetched(self, ok: bool) -> None:
        self.cloud_fetch_btn.setEnabled(True)
        if ok:
            self._update_cloud_age_label()
            if self.settings.get("live_clouds"):
                self._schedule_render()
        else:
            self.cloud_age_label.setText(
                "Cloud data: download failed (offline?) - will retry on "
                "the next update")

    def _on_zoom_changed(self, *_args) -> None:
        self._update_zoom_label()
        self._on_settings_changed()

    def _update_zoom_label(self) -> None:
        self.zoom_value_label.setText(f"{self.zoom_slider.value() / 100:.1f}x")

    def _on_center_coord_changed(self, *_args) -> None:
        self.map_pick.set_center(self.center_lon_spin.value(),
                                 self.center_lat_spin.value())
        self._on_settings_changed()

    def _on_map_picked(self, lon: float, lat: float) -> None:
        # The pick widget already shows the new pin; just push the values
        # into the spins (their valueChanged handles settings + renders).
        # Round like the spins do so the pin and the numbers agree.
        self.center_lon_spin.setValue(round(lon))
        self.center_lat_spin.setValue(round(lat))

    def _apply_center_preset(self, lon: int | None, lat: int | None) -> None:
        if lon is not None:
            self.center_lon_spin.setValue(lon)
        if lat is not None:
            self.center_lat_spin.setValue(lat)

    def _refresh_map_pick_image(self) -> None:
        info = maps_module.list_map_sets().get(self.settings.get("map_set"))
        if info is None:
            return
        self.map_pick.set_map_image(info["day_path"])

    def _on_pick_background(self) -> None:
        current = QColor(*self.settings.get("background_color", [0, 0, 0]))
        color = QColorDialog.getColor(current, self, "Background colour")
        if color.isValid():
            self.settings["background_color"] = [color.red(), color.green(), color.blue()]
            self._update_background_swatch()
            self._on_settings_changed()

    def _update_background_swatch(self) -> None:
        r, g, b = self.settings.get("background_color", [0, 0, 0])
        self.background_btn.setStyleSheet(
            f"background-color: rgb({r},{g},{b}); border: 1px solid #888;")

    def _update_cloud_age_label(self) -> None:
        age = clouds_module.cloud_data_age_seconds()
        if age is None:
            self.cloud_age_label.setText("Cloud data: not downloaded yet")
            return
        minutes = int(age // 60)
        if minutes < 60:
            text = f"{minutes} min"
        else:
            text = f"{minutes // 60} h {minutes % 60} min"
        self.cloud_age_label.setText(
            f"Cloud data: downloaded {text} ago (source refreshes ~every 3 h)")

    # -------------------------------------------------------- multi-monitor
    def _on_monitor_mode_changed(self, *_args) -> None:
        self._update_dependent_controls()
        self._on_settings_changed()
        # Mode changes alter the wallpaper geometry and OS style (span vs
        # per-monitor) - re-apply right away rather than waiting.
        self.trigger_update()

    def _on_monitor_selected(self, index: int) -> None:
        self._selected_monitor = index
        self._load_monitor_view_into_ui()
        self._update_dependent_controls()

    def _monitor_view_widgets(self) -> list[QWidget]:
        return [self.mon_customize_check, self.mon_projection_combo,
                self.mon_center_mode_combo, self.mon_lon_spin,
                self.mon_lat_spin, self.mon_zoom_slider, self.mon_fill_check,
                self.mon_fill_poles_check, self.mon_straight_eq_check]

    def _load_monitor_view_into_ui(self) -> None:
        """Populate the per-monitor editor with the selected monitor's
        overrides (or the global view values as the starting point)."""
        i = self._selected_monitor
        if self._monitors:
            mon = self._monitors[min(i, len(self._monitors) - 1)]
            primary = " (primary)" if mon.get("primary") else ""
            self.mon_info_label.setText(
                f"Monitor {i + 1}{primary}: {mon['width']}x{mon['height']} "
                f"at ({mon['x']}, {mon['y']})")
        else:
            self.mon_info_label.setText("No monitors detected")

        overrides = self.settings.get("monitor_views", {}).get(str(i), {})
        merged = {k: self.settings.get(k) for k in VIEW_KEYS}
        merged.update(overrides)

        for widget in self._monitor_view_widgets():
            widget.blockSignals(True)
        self.mon_customize_check.setChecked(bool(overrides))
        idx = self.mon_projection_combo.findData(
            merged.get("projection", "equirectangular"))
        self.mon_projection_combo.setCurrentIndex(max(0, idx))
        idx = self.mon_center_mode_combo.findData(merged.get("center_mode", "fixed"))
        self.mon_center_mode_combo.setCurrentIndex(max(0, idx))
        self.mon_lon_spin.setValue(int(merged.get("center_lon") or 0))
        self.mon_lat_spin.setValue(int(merged.get("center_lat") or 0))
        self.mon_zoom_slider.setValue(int((merged.get("view_zoom") or 1.0) * 100))
        self.mon_fill_check.setChecked(bool(merged.get("view_fill")))
        poles = merged.get("view_fill_poles")
        self.mon_fill_poles_check.setChecked(True if poles is None else bool(poles))
        self.mon_straight_eq_check.setChecked(
            bool(merged.get("center_straight_equator")))
        for widget in self._monitor_view_widgets():
            widget.blockSignals(False)
        self.mon_zoom_label.setText(f"{self.mon_zoom_slider.value() / 100:.1f}x")

        self.monitor_layout_widget.set_selected(i)
        self.monitor_layout_widget.set_customized(
            {int(k) for k in self.settings.get("monitor_views", {})
             if k.isdigit()})

    def _on_monitor_view_changed(self, *_args) -> None:
        views = self.settings.setdefault("monitor_views", {})
        key = str(self._selected_monitor)
        if self.mon_customize_check.isChecked():
            views[key] = {
                "projection": self.mon_projection_combo.currentData(),
                "center_mode": self.mon_center_mode_combo.currentData(),
                "center_lon": float(self.mon_lon_spin.value()),
                "center_lat": float(self.mon_lat_spin.value()),
                "view_zoom": self.mon_zoom_slider.value() / 100,
                "view_fill": self.mon_fill_check.isChecked(),
                "view_fill_poles": self.mon_fill_poles_check.isChecked(),
                "center_straight_equator": self.mon_straight_eq_check.isChecked(),
            }
        else:
            views.pop(key, None)
        self.mon_zoom_label.setText(f"{self.mon_zoom_slider.value() / 100:.1f}x")
        self.monitor_layout_widget.set_customized(
            {int(k) for k in views if k.isdigit()})
        self._update_dependent_controls()
        settings_module.save_settings(self.settings)
        self._schedule_render()

    def _on_autostart_toggled(self, checked: bool) -> None:
        if checked:
            autostart.enable()
        else:
            autostart.disable()
        self.settings["autostart"] = checked
        settings_module.save_settings(self.settings)

    def _on_pause_toggled(self, checked: bool) -> None:
        self.settings["paused"] = checked
        settings_module.save_settings(self.settings)
        self.pause_btn.setText("Resume Auto-Update" if checked else "Pause Auto-Update")
        self._restart_timer()

    def _restart_timer(self) -> None:
        self.update_timer.stop()
        if not self.settings.get("paused"):
            self.update_timer.start(self.settings["interval_seconds"] * 1000)

    # ----------------------------------------------------------------- maps
    def _refresh_map_list(self) -> None:
        self.map_list.blockSignals(True)
        self.map_list.clear()
        maps = maps_module.list_map_sets()
        selected_row = 0
        for i, (map_id, info) in enumerate(maps.items()):
            size = QImageReader(str(info["day_path"])).size()
            res = (f"  -  {size.width()}x{size.height()}"
                   if size.isValid() else "")
            label = info["name"] + res + ("" if info["builtin"] else "  (custom)")
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, map_id)
            self.map_list.addItem(item)
            if map_id == self.settings.get("map_set"):
                selected_row = i
        if self.map_list.count():
            self.map_list.setCurrentRow(selected_row)
        self.map_list.blockSignals(False)

    def _on_map_selected(self, current: QListWidgetItem, _prev) -> None:
        if current is None:
            return
        map_id = current.data(Qt.UserRole)
        self.settings["map_set"] = map_id
        settings_module.save_settings(self.settings)
        info = maps_module.list_map_sets().get(map_id, {})
        self.delete_map_btn.setEnabled(not info.get("builtin", True))
        self._refresh_map_pick_image()
        self._schedule_render()

    def _refresh_map_download_status(self) -> None:
        missing = map_downloader.missing_sets()
        if not missing:
            self.map_dl_status.setText("All built-in maps are installed.")
        else:
            self.map_dl_status.setText(
                f"{len(missing)} built-in map set(s) not downloaded yet: "
                + ", ".join(missing))

    def _on_download_maps(self) -> None:
        if self._map_dl_worker is not None and self._map_dl_worker.isRunning():
            return
        self.map_dl_btn.setEnabled(False)
        self._map_dl_worker = MapDownloadWorker()
        self._map_dl_worker.progress.connect(self.map_dl_status.setText)
        self._map_dl_worker.finished_ok.connect(self._on_maps_downloaded)
        self._map_dl_worker.finished_err.connect(self._on_maps_download_failed)
        self._map_dl_worker.finished.connect(self._map_dl_worker.deleteLater)
        self._map_dl_worker.finished.connect(
            lambda: setattr(self, "_map_dl_worker", None))
        self._map_dl_worker.start()

    def _on_maps_downloaded(self) -> None:
        from . import render as render_module
        render_module.invalidate_map_cache()
        self.map_dl_btn.setEnabled(True)
        self._refresh_map_download_status()
        self._refresh_map_list()
        self._refresh_map_pick_image()
        self._schedule_render()

    def _on_maps_download_failed(self, message: str) -> None:
        self.map_dl_btn.setEnabled(True)
        self.map_dl_status.setText(f"Download failed: {message}")

    def _on_import_map(self) -> None:
        dialog = ImportMapDialog(self)
        if dialog.exec():
            name, day_path, night_path = dialog.result_values()
            try:
                map_id = maps_module.import_map_set(name, day_path, night_path)
            except maps_module.MapImportError as e:
                QMessageBox.warning(self, "Import failed", str(e))
                return
            self._refresh_map_list()
            self.settings["map_set"] = map_id
            settings_module.save_settings(self.settings)
            self._refresh_map_pick_image()
            self._schedule_render()

    def _on_delete_map(self) -> None:
        item = self.map_list.currentItem()
        if not item:
            return
        map_id = item.data(Qt.UserRole)
        confirm = QMessageBox.question(self, "Delete map", "Remove this imported map?")
        if confirm != QMessageBox.Yes:
            return
        try:
            maps_module.delete_map_set(map_id)
        except maps_module.MapImportError as e:
            QMessageBox.warning(self, "Couldn't delete", str(e))
            return
        self._refresh_map_list()
        self._refresh_map_pick_image()
        self._schedule_render()

    # --------------------------------------------------------------- cities
    def _refresh_city_table(self) -> None:
        self.city_table.setRowCount(len(self.cities))
        for row, city in enumerate(self.cities):
            self.city_table.setItem(row, 0, QTableWidgetItem(city["name"]))
            self.city_table.setItem(row, 1, QTableWidgetItem(city["tz"]))
            coord_text = f"{city['lat']:.2f}, {city['lon']:.2f}"
            self.city_table.setItem(row, 2, QTableWidgetItem(coord_text))
            color_item = QTableWidgetItem("")
            color = city.get("color", [255, 210, 60])
            color_item.setBackground(QColor(*color))
            self.city_table.setItem(row, 3, color_item)

    def _on_add_city(self) -> None:
        dialog = CityDialog(self)
        if dialog.exec():
            self.cities.append(dialog.result_city())
            settings_module.save_cities(self.cities)
            self._refresh_city_table()
            self._schedule_render()

    def _on_edit_city(self) -> None:
        row = self.city_table.currentRow()
        if row < 0:
            return
        dialog = CityDialog(self, existing=self.cities[row])
        if dialog.exec():
            self.cities[row] = dialog.result_city()
            settings_module.save_cities(self.cities)
            self._refresh_city_table()
            self._schedule_render()

    def _on_remove_city(self) -> None:
        row = self.city_table.currentRow()
        if row < 0:
            return
        del self.cities[row]
        settings_module.save_cities(self.cities)
        self._refresh_city_table()
        self._schedule_render()

    # -------------------------------------------------------------- render
    def _blocked_reason(self) -> str | None:
        """Why an automatic render shouldn't run right now, or None."""
        if (self.settings.get("pause_when_display_off", True)
                and not self._power_watcher.display_on):
            return "display off"
        if (self.settings.get("pause_when_fullscreen", True)
                and monitors_module.fullscreen_app_active()):
            return "full-screen app running"
        return None

    def _on_timer_tick(self) -> None:
        """Scheduled auto-update - deferred while a game has a monitor
        fullscreen or the display is asleep, then resumed within seconds
        of the block clearing (resume poll + display power event)."""
        reason = self._blocked_reason()
        if reason:
            from datetime import datetime
            self._update_pending = True
            self._resume_timer.start()
            self.status_label.setText(
                f"Auto-update waiting since "
                f"{datetime.now().strftime('%H:%M')} ({reason})")
            return
        self.trigger_update(paced=True)

    def _try_resume(self) -> None:
        if not self._update_pending:
            self._resume_timer.stop()
            return
        if self._blocked_reason() is None:
            self._update_pending = False
            self._resume_timer.stop()
            self.trigger_update()

    def _on_display_power(self, on: bool) -> None:
        if on and self._update_pending:
            # Give the desktop a moment to settle after wake, then catch
            # up right away instead of waiting for the next poll.
            QTimer.singleShot(1500, self._try_resume)

    def _render_thread_priority(self):
        from PySide6.QtCore import QThread
        if self.settings.get("render_priority", "low") == "low":
            return QThread.LowestPriority
        return QThread.InheritPriority

    def _schedule_render(self) -> None:
        """(Re)start both debounce timers: a quick low-res preview refresh,
        and - a bit later - the full-resolution render that actually
        becomes the desktop wallpaper. Rapid-fire changes (like dragging a
        slider) collapse into a single render of each kind once things
        settle, instead of queuing up a render per tick."""
        self._preview_debounce.start(PREVIEW_DEBOUNCE_MS)
        self._apply_debounce.start(APPLY_DEBOUNCE_MS)

    def _update_busy_indicator(self) -> None:
        busy = (self._worker is not None and self._worker.isRunning()) or \
               (self._preview_worker is not None and self._preview_worker.isRunning())
        self.progress.setVisible(busy)

    def trigger_update(self, apply_wallpaper: bool = True,
                       paced: bool = False) -> None:
        """Full-resolution render, used by the auto-update timer, the
        apply debounce, and the 'Update Now' button - this is the one that
        actually becomes your desktop wallpaper. `paced` (timer renders
        only) spreads the work over paced_render_seconds."""
        if self._worker is not None and self._worker.isRunning():
            # A render is already in flight - remember that the settings
            # changed under it and go again when it finishes, otherwise
            # the wallpaper would silently stay one change behind.
            self._update_queued = True
            return
        width, height = self._current_resolution()
        self.status_label.setText("Rendering…")
        self.progress.show()
        self._worker = RenderWorker(
            dict(self.settings), list(self.cities), str(DEFAULT_OUTPUT),
            width, height, apply_wallpaper=apply_wallpaper, paced=paced,
        )
        self._worker.finished_ok.connect(self._on_render_done)
        self._worker.finished_err.connect(self._on_render_error)
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.finished.connect(self._clear_worker_ref)
        self._worker.start(self._render_thread_priority())

    def trigger_preview_update(self) -> None:
        """Fast, low-resolution render for instant visual feedback while
        editing settings - never touches the actual desktop wallpaper."""
        if self._preview_worker is not None and self._preview_worker.isRunning():
            # A preview render is already running; the debounce timer will
            # fire again shortly after it finishes if more changes came in.
            self._preview_debounce.start(PREVIEW_DEBOUNCE_MS)
            return
        self.progress.show()
        self._preview_worker = RenderWorker(
            dict(self.settings), list(self.cities), str(PREVIEW_OUTPUT),
            PREVIEW_WIDTH, PREVIEW_HEIGHT, apply_wallpaper=False,
        )
        self._preview_worker.finished_ok.connect(self._on_preview_render_done)
        self._preview_worker.finished_err.connect(self._on_render_error)
        self._preview_worker.finished.connect(self._preview_worker.deleteLater)
        self._preview_worker.finished.connect(self._clear_preview_worker_ref)
        self._preview_worker.start(self._render_thread_priority())

    def _clear_worker_ref(self) -> None:
        self._worker = None
        self._update_busy_indicator()
        if self._update_queued:
            self._update_queued = False
            self.trigger_update()

    def _clear_preview_worker_ref(self) -> None:
        self._preview_worker = None
        self._update_busy_indicator()

    def shutdown(self) -> None:
        """Called on application quit - block briefly for any in-flight
        render so we don't tear down the process mid-thread."""
        if self._worker is not None and self._worker.isRunning():
            self._worker.wait(5000)
        if self._preview_worker is not None and self._preview_worker.isRunning():
            self._preview_worker.wait(5000)

    def _show_preview_pixmap(self, output_path: str) -> None:
        self._preview_source = QPixmap(output_path)
        self._rescale_preview()

    def _rescale_preview(self) -> None:
        if self._preview_source is None or self._preview_source.isNull():
            return
        scaled = self._preview_source.scaled(
            max(64, self.preview_label.width()),
            max(64, self.preview_label.height()),
            Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.preview_label.setPixmap(scaled)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._rescale_preview()

    def _on_render_done(self, output_path: str) -> None:
        from datetime import datetime
        self._show_preview_pixmap(output_path)
        self.status_label.setText(f"Last updated {datetime.now().strftime('%H:%M:%S')}")
        self._update_cloud_age_label()

    def _on_preview_render_done(self, output_path: str) -> None:
        self._show_preview_pixmap(output_path)
        self._update_cloud_age_label()

    def _on_render_error(self, message: str) -> None:
        self.status_label.setText(f"Error: {message}")

    def closeEvent(self, event) -> None:
        if self.settings.get("close_behavior", "tray") == "exit":
            event.accept()
            from PySide6.QtWidgets import QApplication
            QApplication.instance().quit()
            return
        event.ignore()
        self.hide()
