from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from .render import render
from .wallpaper import set_wallpaper, detect_desktop
from . import hazards as hazards_module
from . import monitors as monitors_module
from . import planets as planets_module
from . import projections as projections_module

DEFAULT_OUTPUT = Path.home() / ".cache" / "earthwall" / "current.png"
DEFAULT_CITIES = Path.home() / ".config" / "earthwall" / "cities.json"


def _load_cities(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path) as f:
        return json.load(f)


def _detect_resolution() -> tuple[int, int]:
    """Primary monitor resolution (Win32 / xrandr); falls back to 4K."""
    return monitors_module.primary_resolution()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Live real-time Earth wallpaper - flat map, accurate "
                    "day/night terminator, city lights, and labeled markers "
                    "for chosen cities."
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT,
                         help="Where to write the rendered image.")
    parser.add_argument("--cities", type=Path, default=DEFAULT_CITIES,
                         help="Path to a cities JSON file (see cities.json example).")
    parser.add_argument("--width", type=int, default=None)
    parser.add_argument("--height", type=int, default=None)
    parser.add_argument("--interval", type=int, default=300,
                         help="Seconds between updates in daemon mode (default 300 = 5 min).")
    parser.add_argument("--once", action="store_true",
                         help="Render a single frame and exit (don't loop, don't set wallpaper).")
    parser.add_argument("--no-wallpaper", action="store_true",
                         help="Render only; don't attempt to set the desktop wallpaper.")
    parser.add_argument("--desktop", default=None,
                         help="Force a desktop environment (gnome/kde/xfce/cinnamon/mate/sway/"
                              "windows) instead of auto-detecting.")
    projection_ids = [pid for pid, _ in projections_module.display_choices()]
    parser.add_argument("--projection", default="equirectangular",
                         choices=projection_ids,
                         help="Map projection to render (default: equirectangular).")
    parser.add_argument("--center-lon", type=float, default=0.0,
                         help="Longitude to center the map on (default 0).")
    parser.add_argument("--center-mode", default="fixed",
                         choices=["fixed", "subsolar", "antisolar", "sublunar",
                                  "antilunar", "rotating", "storm",
                                  *(f"view_{b}" for b in planets_module.BODIES)],
                         help="'fixed' uses --center-lon; 'subsolar' follows the sun; "
                              "'antisolar' centers the night side; 'sublunar' follows "
                              "the moon; 'antilunar' centers its antipode; 'rotating' "
                              "drifts the view continuously (see --rotation-speed); "
                              "'storm' follows the strongest active hurricane; "
                              "'view_<body>' (sun, moon, mercury..neptune) centers on "
                              "that body's real current sub-point and auto-sets "
                              "--globe-view-distance-km to its real current distance "
                              "(globe projection only).")
    parser.add_argument("--rotation-speed", type=float, default=1.0,
                         help="Degrees of longitude per minute for --center-mode "
                              "rotating (default 1.0 = one revolution per 6 hours).")
    parser.add_argument("--zoom", "--globe-zoom", dest="zoom", type=float,
                         default=1.0,
                         help="Zoom factor, any projection (0.5-8.0).")
    parser.add_argument("--center-lat", "--globe-center-lat", dest="center_lat",
                         type=float, default=0.0,
                         help="Latitude the view is centered on, any projection "
                              "(-90..90; 90 looks straight down at the North Pole).")
    parser.add_argument("--straight-equator", action="store_true",
                         help="Don't curve the equator: center the view "
                              "latitude by panning up/down the normal "
                              "(equatorial) aspect instead of tilting the "
                              "sphere.")
    parser.add_argument("--lat-mode", default="object",
                         choices=["object", "equator", "custom"],
                         help="What the view latitude follows: 'object' = the "
                              "tracked object's / --center-lat's latitude; "
                              "'equator' = always 0° (longitude still follows "
                              "the object); 'custom' = --center-lat always.")
    parser.add_argument("--fill", action="store_true",
                         help="Extend the projection past its edges at the same "
                              "scale (the world wraps around) until it fills the "
                              "screen - no letterbox background visible.")
    parser.add_argument("--no-fill-poles", action="store_true",
                         help="With --fill, only wrap east-west: keep the "
                              "background past the poles instead of "
                              "over-the-pole content.")
    parser.add_argument("--globe-view-distance-km", type=float, default=0.0,
                         help="Globe projection only: view from this many km "
                              "above the surface instead of orthographic "
                              "(0, default) - e.g. 400 (low orbit), 35786 "
                              "(geostationary), 384400 (the Moon).")
    parser.add_argument("--globe-scale-mode", default="fit",
                         choices=["fit", "fit_height", "fit_width", "actual"],
                         help="Globe scale: 'fit' fits the disc to the "
                              "screen's smaller side (default); "
                              "'fit_height'/'fit_width' fill that dimension "
                              "(the other may crop); 'actual' shows Earth at "
                              "its true angular size from the view distance "
                              "(see --globe-view-angle).")
    parser.add_argument("--globe-view-angle", type=float, default=60.0,
                         help="Camera field of view in degrees for "
                              "--globe-scale-mode actual (0.1-120; smaller = "
                              "telephoto, magnifies a distant Earth).")
    parser.add_argument("--show-hurricanes", action="store_true",
                         help="Mark active tropical cyclones (NOAA NHC feed).")
    parser.add_argument("--show-hurricane-cone", action="store_true",
                         help="Draw the NHC forecast uncertainty cone for "
                              "active storms (with --show-hurricanes).")
    parser.add_argument("--model-tracks", default=None, metavar="MODEL,MODEL,...",
                         help="Draw individual numerical-model forecast "
                              "tracks ('noodles'/spaghetti) for active "
                              "storms, e.g. --model-tracks avno,ukx,cmc. "
                              "Available: " +
                              ", ".join(f"{m} ({label})" for m, label in
                                       hazards_module.MODEL_TRACK_CHOICES) +
                              ". ECMWF isn't available - NHC doesn't "
                              "publicly redistribute it. Omit this flag "
                              "for no model tracks.")
    parser.add_argument("--hide-model-track-labels", action="store_true",
                         help="With --model-tracks, draw the coloured "
                              "tracks but skip the model-name legend "
                              "below each storm.")
    parser.add_argument("--show-earthquakes", action="store_true",
                         help="Mark recent earthquakes (USGS feed).")
    parser.add_argument("--quake-min-mag", type=float, default=4.5,
                         help="Minimum earthquake magnitude to show (default 4.5).")
    parser.add_argument("--quake-period", default="day",
                         choices=["hour", "day", "week", "month"],
                         help="Earthquake time window (default day).")
    parser.add_argument("--show-moon", action="store_true",
                         help="Overlay the current moon phase in a corner.")
    parser.add_argument("--moon-position", default="top_right",
                         choices=["top_left", "top_right", "bottom_left", "bottom_right"],
                         help="Which corner the moon phase icon sits in.")
    parser.add_argument("--show-stars", action="store_true",
                         help="Fill the background around non-rectangular projections "
                              "with a star field instead of a flat colour.")
    parser.add_argument("--star-density", type=float, default=1.0,
                         help="Star field density multiplier (default 1.0).")
    parser.add_argument("--twilight-glow", action="store_true",
                         help="Add a warm atmospheric glow along the terminator.")
    parser.add_argument("--night-cloud-darken", type=float, default=0.0,
                         help="0..1, how much clouds darken on the night side (default 0).")
    parser.add_argument("--night-light-brightness", type=float, default=1.0,
                         help="0..1 scale for city night-light intensity (default 1.0).")
    parser.add_argument("--atmosphere-glow", action="store_true",
                         help="Sunlit atmosphere glow around the globe view's limb.")
    parser.add_argument("--atmosphere-glow-intensity", type=float, default=1.0,
                         help="Strength of --atmosphere-glow (default 1.0).")
    parser.add_argument("--moon-glow-intensity", type=float, default=0.0,
                         help="0 = off; how brightly the Moon lights the night side "
                              "it's shining on.")
    parser.add_argument("--show-sun-marker", action="store_true",
                         help="Icon at the point directly under the sun.")
    parser.add_argument("--show-moon-marker", action="store_true",
                         help="Icon at the point directly under the moon.")
    parser.add_argument("--text-scale", type=float, default=1.0,
                         help="Text size multiplier for city labels, quake "
                              "magnitudes, and storm names (0.5-3.0).")
    parser.add_argument("--span", action="store_true",
                         help="Render across all monitors combined and set the "
                              "wallpaper in spanned mode (Windows/GNOME/Cinnamon).")
    args = parser.parse_args()

    if args.span:
        _, _, width, height = monitors_module.virtual_desktop_bounds()
    elif args.width and args.height:
        width, height = args.width, args.height
    else:
        width, height = _detect_resolution()

    cities = _load_cities(args.cities)
    if not cities:
        print(f"[earthwall] No cities loaded from {args.cities} - "
              f"copy the example cities.json there to add markers.", file=sys.stderr)

    view = {
        "projection": args.projection,
        "center_mode": args.center_mode,
        "lat_mode": args.lat_mode,
        "rotation_speed_deg_per_min": args.rotation_speed,
        "zoom": args.zoom,
        "center_lat": args.center_lat,
        "straight_equator": args.straight_equator,
        "fill_screen": args.fill,
        "fill_poles": not args.no_fill_poles,
        "globe_view_distance_km": args.globe_view_distance_km,
        "globe_scale_mode": args.globe_scale_mode,
        "globe_view_angle_deg": args.globe_view_angle,
        "show_moon": args.show_moon,
        "moon_position": args.moon_position,
        "show_stars": args.show_stars,
        "star_density": args.star_density,
        "twilight_glow": args.twilight_glow,
        "night_cloud_darken": args.night_cloud_darken,
        "night_light_brightness": args.night_light_brightness,
        "atmosphere_glow": args.atmosphere_glow,
        "atmosphere_glow_intensity": args.atmosphere_glow_intensity,
        "moon_glow_intensity": args.moon_glow_intensity,
        "show_sun_marker": args.show_sun_marker,
        "show_moon_marker": args.show_moon_marker,
        "text_scale": args.text_scale,
    }

    def render_once(alternate: bool = False) -> None:
        # In daemon mode with wallpaper application we alternate between
        # two output files so the image the desktop is currently showing
        # is never rewritten in place (which flashes black mid-write on
        # most DEs). --once keeps the exact path the user asked for.
        if alternate:
            from .wallpaper import pick_next_wallpaper_path
            output = pick_next_wallpaper_path(args.output)
        else:
            output = args.output
        hurricanes = None
        hazard_style = None
        if args.show_hurricanes or args.center_mode == "storm":
            hurricanes = hazards_module.get_hurricanes()
            if args.show_hurricanes:
                model_ids = None
                if args.model_tracks:
                    model_ids = [m.strip().upper() for m in
                                args.model_tracks.split(",") if m.strip()]
                hazard_style = {
                    "hur_show_cone": args.show_hurricane_cone,
                    "hur_show_models": bool(model_ids),
                    "hur_model_ids": model_ids or hazards_module.DEFAULT_MODEL_IDS,
                    "hur_show_model_labels": not args.hide_model_track_labels,
                }
                for storm in hurricanes or []:
                    bin_no = storm.get("bin_number")
                    if not bin_no:
                        continue
                    try:
                        storm["_track_points"] = hazards_module.fetch_forecast_track(bin_no)
                        if args.show_hurricane_cone:
                            storm["_cone_rings"] = hazards_module.fetch_forecast_cone(bin_no)
                        if model_ids:
                            storm["_model_tracks"] = hazards_module.fetch_model_tracks(
                                storm.get("id"), model_ids)
                    except Exception:
                        pass
        earthquakes = None
        if args.show_earthquakes:
            earthquakes = hazards_module.get_earthquakes(
                min_magnitude=args.quake_min_mag, period=args.quake_period)
        render(output, width, height, cities, when=datetime.now().astimezone(),
               center_lon=args.center_lon, view=view,
               hurricanes=hurricanes, earthquakes=earthquakes,
               hazard_style=hazard_style)
        print(f"[earthwall] {datetime.now().strftime('%H:%M:%S')} rendered -> {output}")
        if not args.no_wallpaper:
            ok = set_wallpaper(output, desktop=args.desktop, spanned=args.span)
            if not ok:
                detected = args.desktop or detect_desktop()
                print(f"[earthwall] could not set wallpaper automatically "
                      f"(desktop detected as '{detected}'). Image is saved at "
                      f"{output} - set it manually or pass --desktop.",
                      file=sys.stderr)

    if args.once:
        render_once(alternate=False)
        return

    print(f"[earthwall] running as daemon, updating every {args.interval}s. Ctrl+C to stop.")
    while True:
        render_once(alternate=not args.no_wallpaper)
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
