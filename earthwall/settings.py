"""
Persistent app settings, stored as JSON at ~/.config/earthwall/settings.json.
Kept deliberately simple (a plain dict) rather than a database - there's
only ever one user's settings and the file is tiny.
"""
from __future__ import annotations

import json
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "earthwall"
SETTINGS_PATH = CONFIG_DIR / "settings.json"
CITIES_PATH = CONFIG_DIR / "cities.json"

DEFAULTS = {
    "map_set": "blue_marble_july",
    "projection": "equirectangular",
    "center_lon": 0.0,
    "center_lat": 0.0,  # view latitude, works for every projection
    # What the view's latitude follows: "object" = the tracked object's /
    # picked location's latitude; "equator" = always 0° (only longitude
    # follows the object); "custom" = the manual latitude slider.
    "center_lat_mode": "object",
    "center_straight_equator": False,  # pan to the latitude instead of tilting
    "view_zoom": 1.0,  # zoom, works for every projection
    "view_fill": False,  # continue the projection past its edges to fill the screen
    "view_fill_poles": True,  # False = only wrap east-west, background past the poles
    # Globe only: 0 = orthographic (infinitely far away, the classic
    # "flat" globe look). >0 = a real perspective view from this many km
    # above the surface - the closer the distance, the less of the sphere
    # fits in the same-size disc (low orbit = a tight zoomed-in cap; lunar
    # distance+ is nearly indistinguishable from orthographic). zoom=1.0
    # always fits the screen the same regardless of distance.
    "globe_view_distance_km": 0.0,
    "center_mode": "fixed",  # fixed|subsolar|antisolar|sublunar|antilunar|rotating|storm
    "background_color": [0, 0, 0],  # letterbox fill for non-rect projections
    "twilight_width_deg": 7.0,
    "interval_seconds": 300,
    "resolution": "auto",  # "auto" or [width, height]
    "autostart": False,
    "live_clouds": False,
    "cloud_opacity": 0.35,
    "paused": False,
    "show_moon_phase": False,
    "moon_position": "top_right",  # top_left | top_right | bottom_left | bottom_right
    "show_stars": False,
    "star_density": 1.0,
    "twilight_glow": False,
    "rotation_speed_deg_per_min": 1.0,  # used when center_mode == "rotating"
    "multi_monitor_mode": "off",  # "off" | "span" | "per_monitor"
    # Per-monitor view overrides for per_monitor mode, keyed by the
    # monitor's index (as a string): each value holds only the view keys
    # that monitor overrides (projection, center_*, view_zoom, view_fill).
    "monitor_views": {},
    "show_hurricanes": False,  # NOAA NHC active tropical cyclones
    "show_earthquakes": False,  # USGS recent earthquakes
    "earthquake_min_mag": 4.5,
    "earthquake_period": "day",  # "hour" | "day" | "week"
    "night_cloud_darken": 0.55,  # 0 = clouds unlit at night like before, 1 = near-black
    "night_light_brightness": 1.0,  # scales city-light intensity, 0..1
    "atmosphere_glow": False,  # sunlit limb glow around the globe view
    "atmosphere_glow_intensity": 1.0,
    "moon_glow_intensity": 0.0,  # 0 = off; light the moon casts on the night side
    "show_sun_marker": False,  # icon at the point directly under the sun
    "show_moon_marker": False,  # icon at the point directly under the moon
    "close_behavior": "tray",  # "tray" | "exit"
    # Graphics: render the wallpaper this many times larger, then
    # downscale - supersampling anti-aliasing for clean edges (globe limb
    # etc.). 1.0 = off.
    "supersampling": 2.0,
    "render_priority": "low",  # "low" | "normal" thread priority for renders
    "pause_when_fullscreen": True,  # skip auto-updates while a game is fullscreen
    "pause_when_display_off": True,  # skip auto-updates while the monitor sleeps
    "cloud_refresh_minutes": 180,  # how old cached clouds may get before re-fetch
    "shadow_brightness": 0.12,  # 0=pitch-black night side, ~0.35=bright shadow
    "marker_time_format": "24h",  # "24h" | "12h" (AM/PM)
    "marker_show_name": True,  # city name in the marker label
    "marker_show_time": True,  # local time in the marker label (dot only if both off)
    # Auto-update renders can be spread over this many seconds in small
    # chunks (with sleeps between) so CPU load stays low; 0 = render at
    # full speed. Manual updates always run at full speed.
    "paced_render_seconds": 0,
    # Per-step processing methods, selectable via the benchmark window.
    "resize_filter": "lanczos",  # source downscale: lanczos|bicubic|bilinear
    "downscale_filter": "lanczos",  # supersample downscale: lanczos|bicubic|box
    "warp_sampling": "bilinear",  # projection warp: bilinear|nearest
    "output_format": "png",  # saved wallpaper: png|jpeg|bmp
}


def load_settings() -> dict:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not SETTINGS_PATH.exists():
        save_settings(DEFAULTS)
        return dict(DEFAULTS)
    try:
        with open(SETTINGS_PATH) as f:
            data = json.load(f)
        # Older versions had zoom/latitude as globe-only settings; carry
        # them over to the projection-independent keys once.
        if "view_zoom" not in data and "globe_zoom" in data:
            data["view_zoom"] = data["globe_zoom"]
        if "center_lat" not in data and "globe_center_lat" in data:
            data["center_lat"] = data["globe_center_lat"]
        data.pop("globe_zoom", None)
        data.pop("globe_center_lat", None)
        # The follow-latitude checkbox became a three-way latitude mode.
        if "center_lat_mode" not in data and "center_follow_lat" in data:
            data["center_lat_mode"] = ("object" if data["center_follow_lat"]
                                       else "custom")
        data.pop("center_follow_lat", None)
        merged = dict(DEFAULTS)
        merged.update(data)
        return merged
    except (json.JSONDecodeError, OSError):
        return dict(DEFAULTS)


def save_settings(settings: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with open(SETTINGS_PATH, "w") as f:
        json.dump(settings, f, indent=2)


def load_cities() -> list[dict]:
    if not CITIES_PATH.exists():
        return []
    try:
        with open(CITIES_PATH) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return []


def save_cities(cities: list[dict]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with open(CITIES_PATH, "w") as f:
        json.dump(cities, f, indent=2)
