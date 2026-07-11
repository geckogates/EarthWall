"""
Rendering happens on a background QThread so the settings window and tray
stay responsive - a 4K render with an unsharp mask pass and a network
fetch for cloud/weather data can take a second or two, which is enough to
make a GUI feel janky if done on the main thread.

The worker also owns the multi-monitor composition: in per-monitor mode
each monitor gets its own view rendered at its own resolution, pasted
into one virtual-desktop-sized image that Windows/GNOME then span across
the physical layout - which is also how different per-monitor wallpapers
work without any per-monitor OS API.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PIL import Image
from PySide6.QtCore import QThread, Signal

from . import clouds as clouds_module
from . import monitors as monitors_module
from . import weather as weather_module
from .render import render_image
from .wallpaper import set_wallpaper

# Keys a monitor-specific view may override; everything else (map set,
# effects, clouds…) is shared across monitors.
VIEW_KEYS = ("projection", "center_mode", "center_lon", "center_lat",
             "center_lat_mode", "center_straight_equator",
             "view_zoom", "view_fill", "view_fill_poles",
             "rotation_speed_deg_per_min")


def _uses_storm_mode(settings: dict) -> bool:
    if settings.get("center_mode") == "storm":
        return True
    return any(v.get("center_mode") == "storm"
               for v in settings.get("monitor_views", {}).values())


def _view_kwargs(view: dict) -> dict:
    """View-dependent render_image() kwargs from a (possibly per-monitor
    merged) settings dict."""
    return dict(
        projection=view.get("projection", "equirectangular"),
        center_mode=view.get("center_mode", "fixed"),
        center_lon=view.get("center_lon", 0.0),
        center_lat=view.get("center_lat", 0.0),
        lat_mode=view.get("center_lat_mode", "object"),
        straight_equator=view.get("center_straight_equator", False),
        zoom=view.get("view_zoom", 1.0),
        fill_screen=view.get("view_fill", False),
        fill_poles=view.get("view_fill_poles", True),
        rotation_speed_deg_per_min=view.get("rotation_speed_deg_per_min", 1.0),
    )


class MapDownloadWorker(QThread):
    """Fetches the built-in map imagery (not shipped in the repo) off the
    GUI thread - the Maps tab's download button."""
    progress = Signal(str)
    finished_ok = Signal()
    finished_err = Signal(str)

    def run(self) -> None:
        try:
            from . import map_downloader
            map_downloader.download_builtin_maps(
                progress=lambda msg: self.progress.emit(msg))
            self.finished_ok.emit()
        except Exception as e:  # noqa: BLE001
            self.finished_err.emit(str(e))


class CloudFetchWorker(QThread):
    """Force-downloads the cloud layer right now (the Weather tab's
    "download clouds now" button), off the GUI thread."""
    finished_fetch = Signal(bool)  # True if a layer was obtained

    def run(self) -> None:
        try:
            layer = clouds_module.get_cloud_layer(timeout=15.0, force=True)
            self.finished_fetch.emit(layer is not None)
        except Exception:  # noqa: BLE001
            self.finished_fetch.emit(False)


class RenderWorker(QThread):
    finished_ok = Signal(str)   # emits the output path on success
    finished_err = Signal(str)  # emits an error message on failure

    def __init__(self, settings: dict, cities: list[dict], output_path: str,
                 width: int, height: int, apply_wallpaper: bool = True):
        super().__init__()
        self.settings = settings
        self.cities = cities
        self.output_path = output_path
        self.width = width
        self.height = height
        self.apply_wallpaper = apply_wallpaper

    # ------------------------------------------------------------ helpers
    def _shared_kwargs(self, when: datetime) -> dict:
        s = self.settings
        cloud_layer = None
        if s.get("live_clouds"):
            cloud_layer = clouds_module.get_cloud_layer()

        # Storm-follow mode needs positions even when the marker layer is
        # off (the storm being followed still gets its marker drawn - you
        # want to see what you're centered on).
        storms = None
        if s.get("show_hurricanes") or _uses_storm_mode(s):
            storms = weather_module.get_hurricanes()
        self._storm_positions = storms
        hurricanes = storms if s.get("show_hurricanes") else None

        earthquakes = None
        if s.get("show_earthquakes"):
            earthquakes = weather_module.get_earthquakes(
                min_magnitude=s.get("earthquake_min_mag", 4.5),
                period=s.get("earthquake_period", "day"))

        return dict(
            when=when,
            map_id=s.get("map_set", "blue_marble_july"),
            twilight_width_deg=s.get("twilight_width_deg", 7.0),
            cloud_layer=cloud_layer,
            cloud_opacity=s.get("cloud_opacity", 0.35),
            background=tuple(s.get("background_color", [0, 0, 0])),
            show_moon=s.get("show_moon_phase", False),
            moon_position=s.get("moon_position", "top_right"),
            show_stars=s.get("show_stars", False),
            star_density=s.get("star_density", 1.0),
            twilight_glow=s.get("twilight_glow", False),
            night_cloud_darken=s.get("night_cloud_darken", 0.0),
            night_light_brightness=s.get("night_light_brightness", 1.0),
            atmosphere_glow=s.get("atmosphere_glow", False),
            atmosphere_glow_intensity=s.get("atmosphere_glow_intensity", 1.0),
            moon_glow_intensity=s.get("moon_glow_intensity", 0.0),
            show_sun_marker=s.get("show_sun_marker", False),
            show_moon_marker=s.get("show_moon_marker", False),
            hurricanes=hurricanes,
            earthquakes=earthquakes,
        )

    def _monitor_view(self, index: int) -> dict:
        """Global view settings merged with this monitor's overrides."""
        view = {k: self.settings.get(k) for k in VIEW_KEYS
                if k in self.settings}
        view.update(self.settings.get("monitor_views", {}).get(str(index), {}))
        return view

    def _render_per_monitor(self, shared: dict, rw: int, rh: int) -> Image.Image:
        """One virtual-desktop-sized canvas with each monitor's own view
        rendered into its rectangle (scaled down for previews, up for
        supersampling)."""
        mons = sorted(monitors_module.enumerate_monitors(),
                      key=lambda m: (m["x"], m["y"]))
        if not mons:
            view = _view_kwargs(self.settings)
            kwargs = {**shared, **view}
            if kwargs.get("center_mode") == "storm":
                kwargs["hurricanes"] = kwargs["hurricanes"] or self._storm_positions
            return render_image(rw, rh, self.cities, **kwargs)

        vx, vy, vw, vh = monitors_module.virtual_desktop_bounds()
        # Previews render the whole layout at a reduced scale; a
        # supersampled wallpaper renders it at an enlarged one.
        scale = min(rw / vw, rh / vh)
        canvas = Image.new("RGB", (max(1, round(vw * scale)),
                                   max(1, round(vh * scale))))
        for i, mon in enumerate(mons):
            view = self._monitor_view(i)
            kwargs = {**shared, **_view_kwargs(view)}
            if kwargs.get("center_mode") == "storm":
                kwargs["hurricanes"] = kwargs["hurricanes"] or self._storm_positions
            w = max(1, round(mon["width"] * scale))
            h = max(1, round(mon["height"] * scale))
            tile = render_image(w, h, self.cities, **kwargs)
            canvas.paste(tile, (round((mon["x"] - vx) * scale),
                                round((mon["y"] - vy) * scale)))
        return canvas

    # ---------------------------------------------------------------- run
    def run(self) -> None:
        try:
            when = datetime.now().astimezone()
            self._storm_positions = None
            shared = self._shared_kwargs(when)
            mode = self.settings.get("multi_monitor_mode", "off")

            # Supersampling: render larger, then LANCZOS down to the real
            # size - anti-aliases every hard edge (globe limb, projection
            # outlines, markers). Previews skip it; they're already tiny
            # and need to be instant.
            ss = 1.0
            if self.apply_wallpaper:
                ss = max(1.0, min(4.0, float(self.settings.get("supersampling", 1.0))))
            rw, rh = round(self.width * ss), round(self.height * ss)

            if mode == "per_monitor":
                final = self._render_per_monitor(shared, rw, rh)
            else:
                kwargs = {**shared, **_view_kwargs(self.settings)}
                if kwargs.get("center_mode") == "storm":
                    kwargs["hurricanes"] = (kwargs["hurricanes"]
                                            or self._storm_positions)
                final = render_image(rw, rh, self.cities, **kwargs)

            if ss > 1.0:
                final = final.resize((max(1, round(final.width / ss)),
                                      max(1, round(final.height / ss))),
                                     Image.LANCZOS)

            output_path = Path(self.output_path)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            final.save(output_path, quality=95)

            if self.apply_wallpaper:
                span = mode in ("span", "per_monitor")
                set_wallpaper(self.output_path, span=span)

            self.finished_ok.emit(self.output_path)
        except Exception as e:  # noqa: BLE001 - surface any failure to the GUI
            self.finished_err.emit(str(e))
