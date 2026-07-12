from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from .render import render
from .wallpaper import set_wallpaper, detect_desktop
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
                              "'view_sun'/'view_moon'/'view_mercury'/'view_venus'/"
                              "'view_mars'/'view_jupiter'/'view_saturn'/'view_uranus'/"
                              "'view_neptune' center on that body's real current "
                              "sub-point and auto-set --globe-view-distance-km to its "
                              "real current distance (globe projection only).")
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
    parser.add_argument("--no-follow-lat", action="store_true",
                         help="Deprecated alias for --lat-mode custom.")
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
                              "(geostationary), 384400 (the Moon). Closer "
                              "distances show less of the sphere in the same "
                              "size disc; zoom=1.0 always fits the screen "
                              "the same regardless of distance.")
    parser.add_argument("--show-hurricanes", action="store_true",
                         help="Mark active tropical cyclones (NOAA NHC feed).")
    parser.add_argument("--show-earthquakes", action="store_true",
                         help="Mark recent earthquakes (USGS feed).")
    parser.add_argument("--quake-min-mag", type=float, default=4.5,
                         help="Minimum earthquake magnitude to show (default 4.5).")
    parser.add_argument("--quake-period", default="day",
                         choices=["hour", "day", "week"],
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
    parser.add_argument("--night-cloud-darken", type=float, default=0.55,
                         help="0..1, how much clouds darken on the night side (default 0.55).")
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
    parser.add_argument("--span", action="store_true",
                         help="Render across all monitors combined and set the "
                              "wallpaper in spanned mode (Windows/GNOME/Cinnamon).")
    args = parser.parse_args()

    if args.span:
        _, _, width, height = monitors_module.virtual_desktop_bounds()
    elif args.width and args.height:
        width, height = args.width, args.height
    else:
        width, height = monitors_module.primary_resolution()

    cities = _load_cities(args.cities)
    if not cities:
        print(f"[earthwall] No cities loaded from {args.cities} - "
              f"copy the example cities.json there to add markers.", file=sys.stderr)

    def render_once() -> None:
        hurricanes = None
        if args.show_hurricanes or args.center_mode == "storm":
            from . import weather as weather_module
            hurricanes = weather_module.get_hurricanes()
        earthquakes = None
        if args.show_earthquakes:
            from . import weather as weather_module
            earthquakes = weather_module.get_earthquakes(
                min_magnitude=args.quake_min_mag, period=args.quake_period)

        render(args.output, width, height, cities, when=datetime.now().astimezone(),
               projection=args.projection, center_lon=args.center_lon,
               center_mode=args.center_mode,
               rotation_speed_deg_per_min=args.rotation_speed,
               zoom=args.zoom,
               center_lat=args.center_lat,
               lat_mode="custom" if args.no_follow_lat else args.lat_mode,
               straight_equator=args.straight_equator,
               fill_screen=args.fill,
               fill_poles=not args.no_fill_poles,
               globe_view_distance_km=args.globe_view_distance_km,
               hurricanes=hurricanes,
               earthquakes=earthquakes,
               show_moon=args.show_moon, moon_position=args.moon_position,
               show_stars=args.show_stars, star_density=args.star_density,
               twilight_glow=args.twilight_glow,
               night_cloud_darken=args.night_cloud_darken,
               night_light_brightness=args.night_light_brightness,
               atmosphere_glow=args.atmosphere_glow,
               atmosphere_glow_intensity=args.atmosphere_glow_intensity,
               moon_glow_intensity=args.moon_glow_intensity,
               show_sun_marker=args.show_sun_marker,
               show_moon_marker=args.show_moon_marker)
        print(f"[earthwall] {datetime.now().strftime('%H:%M:%S')} rendered -> {args.output}")
        if not args.no_wallpaper:
            ok = set_wallpaper(args.output, desktop=args.desktop, span=args.span)
            if not ok:
                detected = args.desktop or detect_desktop()
                print(f"[earthwall] could not set wallpaper automatically "
                      f"(desktop detected as '{detected}'). Image is saved at "
                      f"{args.output} - set it manually or pass --desktop.",
                      file=sys.stderr)

    if args.once:
        render_once()
        return

    print(f"[earthwall] running as daemon, updating every {args.interval}s. Ctrl+C to stop.")
    while True:
        render_once()
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
