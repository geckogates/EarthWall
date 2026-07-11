"""
Free, no-API-key global event feeds drawn on the map as markers:

- Tropical cyclones from the NOAA National Hurricane Center's
  CurrentStorms.json (Atlantic / East & Central Pacific basins - the
  feed NHC itself publishes for its map widgets).
- Earthquakes from the USGS real-time GeoJSON summary feeds.

Same philosophy as clouds.py: these are nice-to-have layers, so every
fetch fails quietly - falling back to a cached copy if one exists, and to
"no data" otherwise. Never let a weather service outage break the
wallpaper.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import requests

CACHE_DIR = Path.home() / ".cache" / "earthwall"

HURRICANE_URL = "https://www.nhc.noaa.gov/CurrentStorms.json"
HURRICANE_CACHE = CACHE_DIR / "hurricanes.json"
HURRICANE_MAX_AGE = 30 * 60  # NHC advisories update every few hours

# {feed} is e.g. "2.5_day": magnitude threshold + window. Using the
# pre-filtered feeds keeps the download small even on a busy day.
QUAKE_URL = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/{feed}.geojson"
QUAKE_CACHE = CACHE_DIR / "earthquakes.json"
QUAKE_MAX_AGE = 15 * 60  # the USGS feeds refresh every minute; be polite

QUAKE_PERIODS = ("hour", "day", "week")


def _read_cache(path: Path, max_age: float) -> list | None:
    """Cached payload if it exists and is fresh, else None."""
    try:
        if path.exists() and time.time() - path.stat().st_mtime < max_age:
            with open(path) as f:
                return json.load(f)
    except Exception:
        pass
    return None


def _read_stale_cache(path: Path) -> list:
    try:
        if path.exists():
            with open(path) as f:
                return json.load(f)
    except Exception:
        pass
    return []


def _write_cache(path: Path, data: list) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as f:
            json.dump(data, f)
    except Exception:
        pass


def get_hurricanes(timeout: float = 6.0) -> list[dict]:
    """Active tropical cyclones as
    [{name, classification, intensity_kt, lat, lon}]. Empty list when
    there are none (or the feed is unreachable and nothing is cached)."""
    cached = _read_cache(HURRICANE_CACHE, HURRICANE_MAX_AGE)
    if cached is not None:
        return cached

    try:
        resp = requests.get(HURRICANE_URL, timeout=timeout)
        resp.raise_for_status()
        raw = resp.json()
        storms = []
        for s in raw.get("activeStorms", []):
            lat = s.get("latitudeNumeric")
            lon = s.get("longitudeNumeric")
            if lat is None or lon is None:
                continue
            intensity = s.get("intensity")
            try:
                intensity = float(intensity)
            except (TypeError, ValueError):
                intensity = None
            storms.append({
                "name": s.get("name", "?"),
                # TD/TS/HU/... - NHC's two-letter classification codes
                "classification": s.get("classification", ""),
                "intensity_kt": intensity,
                "lat": float(lat),
                "lon": float(lon),
            })
        _write_cache(HURRICANE_CACHE, storms)
        return storms
    except Exception:
        return _read_stale_cache(HURRICANE_CACHE)


def get_earthquakes(min_magnitude: float = 4.5, period: str = "day",
                    timeout: float = 6.0) -> list[dict]:
    """Recent earthquakes as [{mag, lat, lon, place, time}] at or above
    `min_magnitude` within the last `period` ("hour"/"day"/"week")."""
    if period not in QUAKE_PERIODS:
        period = "day"
    # Pick the smallest USGS pre-filtered feed that still covers the
    # requested threshold, then filter exactly client-side.
    if min_magnitude >= 4.5:
        feed = f"4.5_{period}"
    elif min_magnitude >= 2.5:
        feed = f"2.5_{period}"
    else:
        feed = f"all_{period}"

    cache_key = {"feed": feed, "min": min_magnitude}
    cached = _read_cache(QUAKE_CACHE, QUAKE_MAX_AGE)
    if cached and isinstance(cached, dict) and cached.get("key") == cache_key:
        return cached["quakes"]

    try:
        resp = requests.get(QUAKE_URL.format(feed=feed), timeout=timeout)
        resp.raise_for_status()
        raw = resp.json()
        quakes = []
        for feat in raw.get("features", []):
            props = feat.get("properties", {})
            coords = feat.get("geometry", {}).get("coordinates", [None, None])
            mag = props.get("mag")
            if mag is None or mag < min_magnitude:
                continue
            if coords[0] is None or coords[1] is None:
                continue
            quakes.append({
                "mag": float(mag),
                "lon": float(coords[0]),
                "lat": float(coords[1]),
                "place": props.get("place", ""),
                "time": props.get("time"),
            })
        _write_cache(QUAKE_CACHE, {"key": cache_key, "quakes": quakes})
        return quakes
    except Exception:
        stale = _read_stale_cache(QUAKE_CACHE)
        if isinstance(stale, dict) and stale.get("key") == cache_key:
            return stale["quakes"]
        return []
