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
    "center_lon": 0.0,
    "center_lat": 0.0,   # Phase 2 focal point Y - honoured once 2.6 lands
    "twilight_width_deg": 7.0,
    "night_darkness": 0.85,
    "interval_seconds": 300,
    "resolution": "auto",  # "auto" or [width, height]
    "autostart": False,
    "live_clouds": False,
    "cloud_opacity": 0.35,
    "cloud_density": 1.0,   # 1.0 = raw satellite coverage; lower thins the field
    "night_view": True,     # False = full daylight map, no terminator/night side
    "start_in_tray": False, # True = launch hidden in the system tray
    # Which profile (a named snapshot under profiles/) is currently
    # loaded. Empty string = no profile loaded, settings.json is being
    # used as an unnamed working draft.
    "active_profile": "",
    # --- Performance / power ---
    # Low usage mode: cap the render resolution and use cheaper resampling
    # so an update takes noticeably less CPU. Useful on laptops on battery
    # or on machines where a background app running a full-res LANCZOS
    # every N minutes is noticeable.
    "low_usage_mode": False,
    # Caps how many row-band chunks the heavy render stages (day/night
    # compositing, cloud resize, sharpening, map loading) run at once -
    # a "max CPU usage" throttle that trades render time for lower peak
    # CPU usage without touching map resolution or quality at all (see
    # render.py's _parallel_* helpers and low_usage_mode above, which is
    # the quality/speed trade instead). 0 = auto (min(cpu count, 16)).
    "max_render_threads": 0,
    # Pause auto-updates while a fullscreen window (typically a game or a
    # video player) is active on any output. Detects fullscreen via the
    # standard X11 _NET_WM_STATE property.
    "pause_on_fullscreen": False,
    # --- Hazard overlays ---
    "show_earthquakes": False,
    "earthquake_min_mag": 4.5,     # only show quakes at/above this magnitude
    "earthquake_period": "week",   # hour | day | week | month
    "show_hurricanes": False,      # active tropical cyclones from NOAA NHC
    # How often (minutes) to pull FRESH hazard data from USGS/NOAA.
    # Between scans the overlay is drawn from the saved cache, so wallpaper
    # updates don't re-download every time. Default 30 min.
    "hazard_scan_minutes": 30,
    # Display customisation for the hazard overlays (keys match
    # render.DEFAULT_HAZARD_STYLE; only the ones the GUI exposes are set).
    "hazard_style": {
        "eq_shape": "circle",
        "eq_color_mode": "magnitude",
        "eq_color": "#FF3B30",
        "eq_size": 1.0,
        "eq_show_magnitude": False,
        "eq_mag_color": "#FFFFFF",
        "eq_mag_text_size": 1.0,
        "hur_shape": "spiral",
        "hur_color_mode": "category",
        "hur_color": "#E91EA0",
        "hur_size": 1.0,
        "hur_show_name": True,
        "hur_show_track": True,
        "hur_show_cone": False,   # forecast uncertainty cone
        "hur_show_models": False, # individual model tracks ("noodles"/spaghetti)
        # Core operational dynamical models (see hazards.MODEL_TRACK_CHOICES).
        # Hardcoded rather than importing hazards.py here to keep this
        # config module dependency-free; kept in sync with
        # hazards.DEFAULT_MODEL_IDS.
        "hur_model_ids": ["AVNO", "UKX", "CMC", "HWRF", "HMON", "NVGM"],
        "hur_show_model_labels": True,  # the colour-coded model-name legend
    },
    # --- Multi-monitor (Phase 2) ---
    # "mirror"      = same map image on every monitor (default, back-compat)
    # "span"        = one wide image stretched across all monitors as one
    #                 virtual desktop; void areas (diagonal layouts, gaps)
    #                 painted with the primary monitor's void_fill.
    # "independent" = each monitor gets its own map view / zoom / pan.
    "monitors_mode": "mirror",
    "monitor_configs": {},  # keyed by monitor index (str) - see monitors.py
    "paused": False,
    "temp_units": "C",  # "C" or "F"
    # --- View layer (projections / viewpoints - see render.DEFAULT_VIEW) ---
    "projection": "equirectangular",
    # What the view is centered on: fixed | subsolar | antisolar |
    # sublunar | antilunar | rotating | storm | view_<body> (sun, moon,
    # mercury..neptune - the body's real current sub-point and distance).
    "center_mode": "fixed",
    # What the view's latitude follows: "object" = the tracked object's
    # latitude; "equator" = always 0° (only longitude follows); "custom"
    # = the manual center_lat value.
    "center_lat_mode": "object",
    "center_straight_equator": False,  # pan to the latitude instead of tilting
    "rotation_speed_deg_per_min": 1.0,  # used when center_mode == "rotating"
    "view_zoom": 1.0,   # projection zoom, works for every projection
    "view_fill": False,  # continue the projection past its edges to fill the screen
    "view_fill_poles": True,  # False = only wrap east-west
    # Globe only: 0 = orthographic (infinitely far away). >0 = a real
    # perspective view from this many km above the surface.
    "globe_view_distance_km": 0.0,
    # Globe scale: "fit" (disc fits the smaller screen side, classic) |
    # "fit_height" | "fit_width" | "actual" (true angular size from the
    # view distance through a globe_view_angle_deg field-of-view camera).
    "globe_scale_mode": "fit",
    "globe_view_angle_deg": 60.0,
    "background_color": [0, 0, 0],  # letterbox fill for non-rect projections
    "show_moon_phase": False,  # moon-phase icon in a wallpaper corner
    "moon_position": "top_right",  # top_left | top_right | bottom_left | bottom_right
    "show_stars": False,
    "star_density": 1.0,
    "twilight_glow": False,
    # "noaa" = built here from NOAA's hourly satellite pictures (cloudgen.py),
    # "ready" = the ready-made map from live-cloud-maps (also the backup).
    "cloud_source": "noaa",
    # How often (minutes, at least 10) Real view (map_set "real_view",
    # realview.py) fetches new satellite pictures: 100-300 MB each time.
    "real_view_minutes": 30,
    # A finer picture (up to 1 km) of just the area on the screen, when
    # zoomed in far enough. The Americas only, for now.
    "real_view_detail": False,
    # How old (minutes) the cached cloud image may get before a re-
    # download is attempted; expiry revalidates against the server's ETag
    # first, so an unchanged image costs ~1 KB, not the full ~7 MB.
    "cloud_refresh_minutes": 180,
    # Ask the server for newer cloud data on EVERY render (cheap ETag
    # check, full download only when the image actually changed).
    "cloud_check_on_render": False,
    "night_cloud_darken": 0.55,  # 0 = clouds unlit at night, 1 = near-black
    "night_light_brightness": 1.0,  # scales city-light intensity
    "atmosphere_glow": False,  # sunlit limb glow around the globe view
    "atmosphere_glow_intensity": 1.0,
    "moon_glow_intensity": 0.0,  # 0 = off; light the moon casts on the night side
    "show_sun_marker": False,  # icon at the point directly under the sun
    "show_moon_marker": False,  # icon at the point directly under the moon
    # Text size multiplier for city labels, earthquake magnitude numbers,
    # and storm names (0.5-3.0; markers/glyphs keep their own size).
    "marker_text_scale": 1.0,
    # --- Advanced graphics (benchmark-tunable pipeline knobs) ---
    # Render this many times larger then downscale - supersampling anti-
    # aliasing for clean edges (globe limb etc.). 1.0 = off.
    "supersampling": 2.0,
    "render_priority": "low",  # "low" | "normal" thread priority for renders
    "pause_when_display_off": True,  # skip auto-updates while the monitor sleeps
    # Auto-update renders can be spread over this many seconds in small
    # chunks (with sleeps between) so CPU load stays low; 0 = full speed.
    # Manual updates always run at full speed.
    "paced_render_seconds": 0,
    "resize_filter": "lanczos",  # source downscale: lanczos|bicubic|bilinear|box
    "downscale_filter": "lanczos",  # supersample downscale: lanczos|bicubic|box
    "warp_sampling": "bilinear",  # projection warp: bilinear|nearest
    "output_format": "png",  # saved wallpaper: png|jpeg|bmp
    "close_behavior": "tray",  # closing the settings window: "tray" | "exit"
    # Which settings window to open: "fork" = the reorganized 5-tab
    # layout (gui_settings_window.py); "classic" = upstream's original
    # window exactly as it ships (gui_main_window.py). The --classic
    # command-line flag forces the latter for a one-off look.
    "ui_layout": "fork",
}


def load_settings() -> dict:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not SETTINGS_PATH.exists():
        save_settings(DEFAULTS)
        return dict(DEFAULTS)
    try:
        with open(SETTINGS_PATH) as f:
            data = json.load(f)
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


# ---------- import / export bundles ---------------------------------------

# The bundle format is a plain JSON object with two top-level keys plus a
# small header. Keeping it human-readable and stable across versions is
# deliberate: users may hand-edit these or share them between machines,
# and a rigid schema would just create upgrade pain later on.
EXPORT_SCHEMA_VERSION = 1


def export_bundle(settings: dict, cities: list[dict]) -> dict:
    """Build a JSON-serialisable dict containing everything that makes a
    user's EarthWall setup unique - settings AND cities plus any per-
    city notes / weather flags / label styling. Written to disk via
    ``json.dump`` in the GUI's export handler."""
    return {
        "kind": "earthwall-settings-bundle",
        "schema": EXPORT_SCHEMA_VERSION,
        "settings": dict(settings),
        "cities": list(cities),
    }


def import_bundle(bundle: dict) -> tuple[dict, list[dict]]:
    """Parse a bundle dict (typically loaded from a user's JSON file)
    into the (settings, cities) pair the app uses at runtime.

    We're liberal about what we accept: missing fields fall back to
    defaults, unexpected fields are ignored, and if the top-level shape
    is completely wrong (e.g. the file isn't ours at all) we raise a
    ValueError so the caller can show a friendly message rather than
    silently trashing the user's config with a half-loaded bundle."""
    if not isinstance(bundle, dict):
        raise ValueError("Not an EarthWall settings bundle (expected a JSON object).")
    if bundle.get("kind") != "earthwall-settings-bundle":
        raise ValueError(
            "Not an EarthWall settings bundle - the file doesn't have the "
            "expected 'kind' marker. Are you sure it was exported from EarthWall?"
        )
    settings_in = bundle.get("settings") or {}
    cities_in = bundle.get("cities") or []
    if not isinstance(settings_in, dict) or not isinstance(cities_in, list):
        raise ValueError("Bundle is malformed (settings must be an object, cities a list).")
    # Merge on top of DEFAULTS so any new keys the current version
    # expects are populated even if the bundle is from an older release.
    merged = dict(DEFAULTS)
    merged.update(settings_in)
    return merged, cities_in
