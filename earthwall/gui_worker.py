"""
Rendering happens on a background QThread so the settings window and tray
stay responsive - a 4K render with an unsharp mask pass and network fetches
for cloud and weather data can take a second or two, enough to make a GUI
feel janky if done on the main thread.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from . import clouds as clouds_module
from . import weather as weather_module
from .render import render
from .wallpaper import set_wallpaper


def view_from_settings(s: dict) -> dict:
    """Build the render view dict (see render.DEFAULT_VIEW) from the
    settings keys the View / Advanced Graphics tabs write."""
    return {
        "projection": s.get("projection", "equirectangular"),
        "center_mode": s.get("center_mode", "fixed"),
        "lat_mode": s.get("center_lat_mode", "object"),
        "straight_equator": s.get("center_straight_equator", False),
        "rotation_speed_deg_per_min": s.get("rotation_speed_deg_per_min", 1.0),
        "zoom": s.get("view_zoom", 1.0),
        "center_lat": s.get("center_lat", 0.0),
        "fill_screen": s.get("view_fill", False),
        "fill_poles": s.get("view_fill_poles", True),
        "globe_view_distance_km": s.get("globe_view_distance_km", 0.0),
        "globe_scale_mode": s.get("globe_scale_mode", "fit"),
        "globe_view_angle_deg": s.get("globe_view_angle_deg", 60.0),
        "background": tuple(s.get("background_color", (0, 0, 0))),
        "show_stars": s.get("show_stars", False),
        "star_density": s.get("star_density", 1.0),
        "twilight_glow": s.get("twilight_glow", False),
        "night_cloud_darken": s.get("night_cloud_darken", 0.0),
        "night_light_brightness": s.get("night_light_brightness", 1.0),
        "atmosphere_glow": s.get("atmosphere_glow", False),
        "atmosphere_glow_intensity": s.get("atmosphere_glow_intensity", 1.0),
        "moon_glow_intensity": s.get("moon_glow_intensity", 0.0),
        "show_moon": s.get("show_moon_phase", False),
        "moon_position": s.get("moon_position", "top_right"),
        "show_sun_marker": s.get("show_sun_marker", False),
        "show_moon_marker": s.get("show_moon_marker", False),
        "resize_filter": s.get("resize_filter", "lanczos"),
        "warp_sampling": s.get("warp_sampling", "bilinear"),
        "text_scale": s.get("marker_text_scale", 1.0),
    }


class RenderWorker(QThread):
    finished_ok = Signal(str)   # emits the output path on success
    finished_err = Signal(str)  # emits an error message on failure

    def __init__(self, settings: dict, cities: list[dict], output_path: str,
                 width: int, height: int, apply_wallpaper: bool = True,
                 monitor_layout=None, is_preview: bool = False,
                 paced: bool = False):
        super().__init__()
        self.settings = settings
        self.cities = cities
        self.output_path = output_path
        self.width = width
        self.height = height
        self.apply_wallpaper = apply_wallpaper
        # True for unattended auto-update renders: spreads the render's
        # CPU work over settings["paced_render_seconds"] (see _make_pacer)
        # so background updates never register as a load spike. Manual
        # "Update Now" and previews stay full speed.
        self.paced = paced
        # True for the in-app live preview; enables the monitor-overlay
        # visual so users can see which parts of the composed map will
        # land on which physical screen in multi-monitor modes.
        self.is_preview = is_preview
        # Optional MonitorLayout snapshot. When present the render honours
        # monitors_mode / zoom / focal / void fill; when None the render
        # runs in classic single-image mode. Layout is captured on the
        # main thread and passed in - QScreen access from a worker thread
        # is unsupported on some platforms.
        self.monitor_layout = monitor_layout

    def _pos_fraction(self, key: str, axis: str) -> float:
        """Convert a stored pixel map offset into a fraction of the
        virtual-desktop dimension on the given axis. Uses the layout the
        render will actually target so the fraction is correct; falls
        back to the render's own width/height when no layout is set.

        Storing the offset in pixels (nice for the UI) but rendering it
        as a fraction is what keeps the same offset looking identical in
        the low-res preview and the full-res wallpaper - a raw pixel
        count would shift by the wrong amount at preview scale."""
        px = (self.settings.get("monitor_configs", {})
              .get("0", {}).get(key, 0))
        if not px:
            return 0.0
        if self.monitor_layout is not None:
            ref = (self.monitor_layout.virtual_width if axis == "x"
                   else self.monitor_layout.virtual_height)
        else:
            ref = self.width if axis == "x" else self.height
        return px / max(1, ref)

    def _gather_weather(self) -> dict:
        """Fetch weather for any city with show_weather set. Uses the
        weather module's per-city cache + backoff, so this is very cheap
        on the steady-state case (all cached, no network); expensive only
        on the first render after startup or after a long pause."""
        result = {}
        for i, city in enumerate(self.cities):
            if not city.get("show_weather"):
                continue
            reading = weather_module.get_weather(city["lat"], city["lon"])
            if reading is not None:
                result[i] = reading
        return result

    # A single projection render hits roughly this many pace() checkpoints
    # (pipeline stages + warp bands - see render.py / projections.py).
    _CHECKPOINTS_PER_RENDER = 11

    def _make_pacer(self):
        """A callable slept at render checkpoints, spreading a paced
        (auto-update) render over roughly `paced_render_seconds` so its
        CPU load stays in short bursts instead of one solid spike."""
        if not self.paced or self.is_preview:
            return None
        total = float(self.settings.get("paced_render_seconds", 0))
        if total <= 0:
            return None
        import time as _time
        renders = 1
        if self.settings.get("projection") == "globe_antipode":
            renders = 2
        if (self.settings.get("monitors_mode") == "independent"
                and self.monitor_layout is not None):
            renders *= max(1, self.monitor_layout.count)
        delay = total / (renders * self._CHECKPOINTS_PER_RENDER)
        return lambda: _time.sleep(delay)

    def run(self) -> None:
        try:
            cloud_layer = None
            if self.settings.get("live_clouds"):
                cloud_layer = clouds_module.get_cloud_layer(
                    max_age=max(5, int(self.settings.get(
                        "cloud_refresh_minutes", 180))) * 60,
                    check_newer=bool(self.settings.get(
                        "cloud_check_on_render", False)))

            weather_by_city = self._gather_weather()

            # Hazard overlays (optional, best-effort - never block or fail
            # the render if the network is down).
            earthquakes = None
            if self.settings.get("show_earthquakes"):
                try:
                    from . import hazards as hazards_module
                    scan_min = self.settings.get("hazard_scan_minutes", 30)
                    earthquakes = hazards_module.get_earthquakes(
                        self.settings.get("earthquake_min_mag", 4.5),
                        self.settings.get("earthquake_period", "week"),
                        ttl=max(1, int(scan_min)) * 60,
                    )
                except Exception:
                    earthquakes = None
            hurricanes = None
            if self.settings.get("show_hurricanes"):
                try:
                    from . import hazards as hazards_module
                    scan_min = self.settings.get("hazard_scan_minutes", 30)
                    ttl = max(1, int(scan_min)) * 60
                    hurricanes = hazards_module.get_hurricanes(ttl=ttl)
                    hstyle = self.settings.get("hazard_style") or {}
                    show_track = hstyle.get("hur_show_track", True)
                    show_cone = hstyle.get("hur_show_cone", False)
                    show_models = hstyle.get("hur_show_models", False)
                    model_ids = (hstyle.get("hur_model_ids")
                                or hazards_module.DEFAULT_MODEL_IDS)
                    # Attach forecast track/cone/model-track geometry per
                    # storm - each fetch is independently best-effort so
                    # one storm's failure never drops the others or the
                    # markers themselves.
                    for storm in hurricanes or []:
                        bin_no = storm.get("bin_number")
                        if not bin_no:
                            continue
                        if show_track:
                            try:
                                storm["_track_points"] = \
                                    hazards_module.fetch_forecast_track(bin_no, ttl=ttl)
                            except Exception:
                                pass
                        if show_cone:
                            try:
                                storm["_cone_rings"] = \
                                    hazards_module.fetch_forecast_cone(bin_no, ttl=ttl)
                            except Exception:
                                pass
                        if show_models:
                            try:
                                storm["_model_tracks"] = hazards_module.fetch_model_tracks(
                                    storm.get("id"), model_ids, ttl=ttl)
                            except Exception:
                                pass
                except Exception:
                    hurricanes = None

            # "Follow strongest storm" center mode needs storm positions
            # even when hurricane markers themselves are switched off.
            storm_positions = None
            if (self.settings.get("center_mode") == "storm"
                    and hurricanes is None):
                try:
                    from . import hazards as hazards_module
                    storm_positions = hazards_module.get_hurricanes(
                        ttl=max(1, int(self.settings.get(
                            "hazard_scan_minutes", 30))) * 60)
                except Exception:
                    storm_positions = None

            # In low-usage mode, cap the render resolution to 1920x1080
            # (per axis) - the DE scales it up to the actual monitor size
            # cheaply. A 4K render is 4x the pixels of 1080p, and the
            # difference at wallpaper viewing distance is basically nil.
            # Preview render size is already small, so we leave it alone.
            r_w, r_h = self.width, self.height
            if self.settings.get("low_usage_mode") and not self.is_preview:
                cap = 1920
                if r_w > cap:
                    scale = cap / r_w
                    r_w = cap
                    r_h = max(1, int(round(self.height * scale)))

            # Supersampling anti-aliasing for the real wallpaper (globe
            # limb, projection edges, marker text). Previews skip it -
            # they're already tiny and need to be instant. Off in
            # low-usage mode, which is about spending less CPU, not more.
            supersample = 1.0
            if (not self.is_preview
                    and not self.settings.get("low_usage_mode")):
                supersample = float(self.settings.get("supersampling", 1.0))

            # The saved format is a graphics setting (PNG = lossless,
            # JPEG = smaller/faster, BMP = fastest save); render() picks
            # the encoder from the output suffix.
            fmt = self.settings.get("output_format", "png")
            suffix = {"png": ".png", "jpeg": ".jpg", "bmp": ".bmp"}.get(fmt, ".png")
            output_path = str(Path(self.output_path).with_suffix(suffix))

            render(
                output_path,
                r_w,
                r_h,
                self.cities,
                when=datetime.now().astimezone(),
                map_id=self.settings.get("map_set", "blue_marble_july"),
                center_lon=self.settings.get("center_lon", 0.0),
                twilight_width_deg=self.settings.get("twilight_width_deg", 7.0),
                night_darkness=self.settings.get("night_darkness", 0.85),
                cloud_layer=cloud_layer,
                cloud_opacity=self.settings.get("cloud_opacity", 0.35),
                cloud_density=self.settings.get("cloud_density", 1.0),
                night_view=self.settings.get("night_view", True),
                temp_units=self.settings.get("temp_units", "C"),
                weather_by_city=weather_by_city,
                # --- Multi-monitor (Phase 2.6) ---
                center_lat=self.settings.get("center_lat", 0.0),
                monitors_mode=self.settings.get("monitors_mode", "mirror"),
                monitor_layout=self.monitor_layout,
                map_zoom=(self.settings.get("monitor_configs", {})
                          .get("0", {}).get("zoom", 1.0)),
                # Convert the stored PIXEL offset into a fraction of the
                # virtual desktop, so the offset renders identically at
                # preview and full resolution. Reference size is the
                # layout we're rendering onto (its virtual dimensions).
                map_pos_x=self._pos_fraction("map_pos_x", axis="x"),
                map_pos_y=self._pos_fraction("map_pos_y", axis="y"),
                tile_map=bool((self.settings.get("monitor_configs", {})
                               .get("0", {}).get("tile_map", False))),
                void_fill_color=(self.settings.get("monitor_configs", {})
                                 .get("0", {}).get("void_fill_color", "#000000")),
                void_fill_image=(self.settings.get("monitor_configs", {})
                                 .get("0", {}).get("void_fill_image")),
                monitor_configs=self.settings.get("monitor_configs"),
                earthquakes=earthquakes,
                hurricanes=hurricanes,
                hazard_style=self.settings.get("hazard_style"),
                preview_show_monitor_overlay=self.is_preview,
                low_usage=bool(self.settings.get("low_usage_mode")),
                view=dict(view_from_settings(self.settings),
                          storm_positions=storm_positions),
                pace=self._make_pacer(),
                supersample=supersample,
                downscale_filter=self.settings.get("downscale_filter", "lanczos"),
            )

            if self.apply_wallpaper:
                # Use spanned mode when the render was composed at
                # virtual-desktop dimensions, so DEs stretch it as one
                # image across all monitors rather than tiling per screen.
                spanned = (self.settings.get("monitors_mode", "mirror")
                           in ("span", "independent")
                           and self.monitor_layout is not None)
                set_wallpaper(output_path, spanned=spanned)

            self.finished_ok.emit(output_path)
        except Exception as e:  # noqa: BLE001 - surface any failure to the GUI
            self.finished_err.emit(str(e))
