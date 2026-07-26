"""
Optional map overlays for live natural-hazard data:

- Earthquakes from the USGS Earthquake Hazards Program (public, no-auth
  GeoJSON). We use the pre-built CDN-cached summary feeds when the chosen
  magnitude/period bucket matches one exactly (fastest, ~1 min fresh),
  and fall back to the parameterised FDSN query for arbitrary
  magnitude+window combinations.
- Active tropical cyclones (hurricanes/typhoons/depressions) from NOAA's
  National Hurricane Center CurrentStorms.json index, plus three optional
  extras fetched per storm: the official forecast track and uncertainty
  cone (GeoJSON from NHC's public ArcGIS map service - the same data
  their own interactive map renders from) and individual numerical-model
  "spaghetti" tracks (from NHC's public ATCF aid-deck feed - the raw
  per-model guidance forecasters look at, not just the single consensus
  line).

Robustness rules mirror clouds.py / weather.py (learned the hard way):

1. Everything is cached to disk with a short TTL and served from an
   in-memory copy, so the render threads never block on the network and
   a brief outage doesn't wipe the overlay - the last good data keeps
   showing until a fetch succeeds.
2. All fetch/cache work is serialised behind a lock; the preview worker
   and full-res worker can both ask at once.
3. Disk cache writes are atomic (temp file + os.replace) so a reader can
   never observe a half-written file.
4. A failed fetch backs off rather than hammering the server, and NEVER
   raises into the renderer - the overlay is a nice-to-have, not
   something worth failing a wallpaper render over.

All network access is best-effort. If USGS/NOAA is unreachable the
functions return an empty list (or the last cached data), and the
renderer simply draws no hazard markers.
"""
from __future__ import annotations

import gzip
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import requests

CACHE_DIR = Path.home() / ".cache" / "earthwall"

# ---- Earthquakes ---------------------------------------------------------

USGS_SUMMARY = ("https://earthquake.usgs.gov/earthquakes/feed/v1.0/"
                "summary/{mag}_{period}.geojson")
USGS_QUERY = "https://earthquake.usgs.gov/fdsnws/event/1/query"

# The pre-built summary feeds exist only for these exact buckets.
_SUMMARY_MAGS = {"significant", "4.5", "2.5", "1.0", "all"}
_SUMMARY_PERIODS = {"hour", "day", "week", "month"}

# Map the GUI's period choices to (summary-period, seconds) pairs.
PERIOD_SECONDS = {
    "hour": 3600,
    "day": 86400,
    "week": 7 * 86400,
    "month": 30 * 86400,
}

_eq_lock = threading.Lock()
_eq_cache: dict[str, tuple[float, list]] = {}   # key -> (fetched_at, quakes)
_eq_last_attempt: dict[str, float] = {}
_EQ_TTL = 5 * 60           # 5 minutes - quakes update ~1 min but 5 is plenty
_RETRY_BACKOFF = 120       # after a failure, wait before retrying the same key


def _summary_mag_bucket(min_mag: float) -> str | None:
    """Return the summary-feed magnitude bucket whose threshold is <=
    min_mag and closest to it, or None if a parameterised query is a
    better fit. We only use a summary feed when its threshold is at or
    below the requested minimum (so we don't miss events), then filter
    client-side up to min_mag."""
    # Thresholds of the numeric buckets.
    for thr in (4.5, 2.5, 1.0):
        if min_mag >= thr:
            return str(thr)
    return None  # min_mag < 1.0 -> use "all" via query for exactness


def _cache_file(key: str) -> Path:
    safe = key.replace("/", "_").replace(":", "_")
    return CACHE_DIR / f"quakes_{safe}.json"


def _load_eq_cache(key: str, ttl: float | None = None) -> list | None:
    path = _cache_file(key)
    eff_ttl = _EQ_TTL if ttl is None else ttl
    try:
        if not path.exists():
            return None
        if time.time() - path.stat().st_mtime > eff_ttl:
            return None
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _save_eq_cache(key: str, quakes: list) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path = _cache_file(key)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(quakes, f)
        os.replace(tmp, path)
    except Exception:
        pass


def _parse_features(features: list, min_mag: float) -> list:
    """Normalise USGS GeoJSON features into simple dict rows.

    GeoJSON coordinate order is [lon, lat, depth_km]; time/updated are
    epoch MILLISECONDS. mag can be null (quarry blasts, brand-new
    automatic solutions) - those are skipped."""
    out = []
    for feat in features:
        try:
            props = feat.get("properties") or {}
            geom = feat.get("geometry") or {}
            coords = geom.get("coordinates") or []
            if len(coords) < 2:
                continue
            mag = props.get("mag")
            if mag is None or mag < min_mag:
                continue
            lon, lat = float(coords[0]), float(coords[1])
            depth = float(coords[2]) if len(coords) > 2 and coords[2] is not None else None
            out.append({
                "id": feat.get("id"),
                "lon": lon,
                "lat": lat,
                "depth_km": depth,
                "mag": float(mag),
                "place": props.get("place") or "",
                "time_ms": props.get("time"),
                "url": props.get("url") or "",
            })
        except Exception:
            continue
    # Strongest first, so bigger quakes draw on top.
    out.sort(key=lambda q: q["mag"], reverse=True)
    return out


def get_earthquakes(min_magnitude: float, period: str,
                    force: bool = False, ttl: float | None = None) -> list:
    """Return a list of earthquake dicts for the given minimum magnitude
    and time window ('hour'|'day'|'week'|'month').

    `ttl` (seconds) controls how long cached data is reused before a
    fresh network fetch - pass the user's chosen scan interval here. When
    None, falls back to the module default. Between scans the data is
    served from the on-disk cache file, so nothing is re-downloaded and
    resources are saved; only after `ttl` elapses does the cache file get
    refreshed from the network.

    Cheap and safe to call from a render thread: served from cache when
    fresh, network fetch otherwise, empty list on any failure. Never
    raises."""
    period = period if period in _SUMMARY_PERIODS else "day"
    min_magnitude = max(0.0, float(min_magnitude))
    key = f"{min_magnitude:.1f}_{period}"
    eff_ttl = _EQ_TTL if ttl is None else max(0.0, float(ttl))

    with _eq_lock:
        # In-memory fresh?
        cached = _eq_cache.get(key)
        now = time.time()
        if cached and not force and now - cached[0] < eff_ttl:
            return cached[1]
        # Disk fresh?
        disk = _load_eq_cache(key, eff_ttl) if not force else None
        if disk is not None:
            _eq_cache[key] = (now, disk)
            return disk
        # Back off after a recent failure.
        last = _eq_last_attempt.get(key, 0.0)
        if not force and now - last < _RETRY_BACKOFF:
            return cached[1] if cached else []
        _eq_last_attempt[key] = now

        features = _fetch_eq_features(min_magnitude, period)
        if features is None:
            # Fetch failed - serve stale in-memory copy if we have one.
            return cached[1] if cached else []
        quakes = _parse_features(features, min_magnitude)
        _eq_cache[key] = (now, quakes)
        _save_eq_cache(key, quakes)
        return quakes


def _fetch_eq_features(min_mag: float, period: str) -> list | None:
    """Fetch raw features from USGS, preferring the CDN summary feed when
    the bucket fits, else the FDSN query. Returns None on failure."""
    bucket = _summary_mag_bucket(min_mag)
    try:
        if bucket is not None:
            url = USGS_SUMMARY.format(mag=bucket, period=period)
            r = requests.get(url, timeout=15)
            r.raise_for_status()
            return (r.json() or {}).get("features") or []
        # Arbitrary/very-low magnitude - parameterised query.
        seconds = PERIOD_SECONDS.get(period, 86400)
        start = datetime.fromtimestamp(time.time() - seconds, tz=timezone.utc)
        params = {
            "format": "geojson",
            "starttime": start.strftime("%Y-%m-%dT%H:%M:%S"),
            "minmagnitude": f"{min_mag:.2f}",
            "orderby": "magnitude",
            "limit": "2000",
        }
        r = requests.get(USGS_QUERY, params=params, timeout=20)
        r.raise_for_status()
        return (r.json() or {}).get("features") or []
    except Exception:
        return None


# ---- Hurricanes / tropical cyclones -------------------------------------

NHC_CURRENT = "https://www.nhc.noaa.gov/CurrentStorms.json"

_hur_lock = threading.Lock()
_hur_cache: tuple[float, list] | None = None
_hur_last_attempt: float = 0.0
_HUR_TTL = 30 * 60         # NHC advisories update every 3-6h; 30 min is fine


def _hur_cache_file() -> Path:
    return CACHE_DIR / "hurricanes.json"


def _load_hur_cache(ttl: float | None = None) -> list | None:
    path = _hur_cache_file()
    eff_ttl = _HUR_TTL if ttl is None else ttl
    try:
        if not path.exists():
            return None
        if time.time() - path.stat().st_mtime > eff_ttl:
            return None
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _save_hur_cache(storms: list) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path = _hur_cache_file()
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(storms, f)
        os.replace(tmp, path)
    except Exception:
        pass


# Saffir-Simpson-ish category from max sustained wind in knots. NHC uses
# TD (<34kt), TS (34-63), then Cat 1-5. We map to a simple label + a
# rank used for marker sizing/colour.
def category_from_wind_kt(wind_kt: float | None) -> tuple[str, int]:
    if wind_kt is None:
        return "?", 0
    w = wind_kt
    if w < 34:
        return "TD", 0          # tropical depression
    if w < 64:
        return "TS", 1          # tropical storm
    if w < 83:
        return "C1", 2
    if w < 96:
        return "C2", 3
    if w < 113:
        return "C3", 4
    if w < 137:
        return "C4", 5
    return "C5", 6


def _to_float(v) -> float | None:
    try:
        if v is None:
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _parse_storms(data: dict) -> list:
    """Normalise the CurrentStorms.json payload into simple storm dicts.

    The feed's exact shape has shifted over the years, so we're liberal
    about field names: we look for a list under 'activeStorms' (current)
    or fall back to the top-level list, and pull lat/lon/intensity from
    whatever keys are present."""
    storms_in = []
    if isinstance(data, dict):
        storms_in = data.get("activeStorms") or data.get("storms") or []
    elif isinstance(data, list):
        storms_in = data

    out = []
    for s in storms_in:
        try:
            if not isinstance(s, dict):
                continue
            lat = _to_float(s.get("latitudeNumeric"))
            if lat is None:
                lat = _parse_coord(s.get("latitude"))
            lon = _to_float(s.get("longitudeNumeric"))
            if lon is None:
                lon = _parse_coord(s.get("longitude"))
            if lat is None or lon is None:
                continue
            wind = _to_float(s.get("intensity")) or _to_float(s.get("intensityKt"))
            cat_label, cat_rank = category_from_wind_kt(wind)
            out.append({
                "id": s.get("id") or s.get("binNumber") or s.get("stormId"),
                "name": s.get("name") or s.get("tcName") or "Unnamed",
                "lat": lat,
                "lon": lon,
                "wind_kt": wind,
                "category": cat_label,
                "cat_rank": cat_rank,
                "classification": s.get("classification") or "",
                "basin": s.get("basin") or "",
                "movement": s.get("movement") or "",
                "pressure_mb": _to_float(s.get("pressure")),
                # NHC's per-storm slot id (e.g. "AT2"), used to look up
                # its forecast track/cone on the ArcGIS service below -
                # NOT a URL itself, CurrentStorms.json only links to
                # shapefile/KMZ downloads, never GeoJSON directly.
                "bin_number": s.get("binNumber") or "",
            })
        except Exception:
            continue
    # Strongest first.
    out.sort(key=lambda s: s["cat_rank"], reverse=True)
    return out


def _parse_coord(v) -> float | None:
    """Parse an NHC coordinate like '23.4N' / '81.2W' into a signed float."""
    if v is None:
        return None
    try:
        s = str(v).strip().upper()
        if not s:
            return None
        sign = 1.0
        if s[-1] in "SW":
            sign = -1.0
            s = s[:-1]
        elif s[-1] in "NE":
            s = s[:-1]
        return sign * float(s)
    except (ValueError, IndexError):
        return None


def get_hurricanes(force: bool = False, ttl: float | None = None) -> list:
    """Return a list of active tropical cyclone dicts. Cheap/safe from a
    render thread; empty list on any failure; never raises.

    `ttl` (seconds) sets how long cached storm data is reused before a
    fresh fetch - pass the user's scan interval. Between scans data comes
    from the on-disk cache, saving repeated downloads."""
    global _hur_cache, _hur_last_attempt
    eff_ttl = _HUR_TTL if ttl is None else max(0.0, float(ttl))
    with _hur_lock:
        now = time.time()
        if _hur_cache and not force and now - _hur_cache[0] < eff_ttl:
            return _hur_cache[1]
        disk = _load_hur_cache(eff_ttl) if not force else None
        if disk is not None:
            _hur_cache = (now, disk)
            return disk
        if not force and now - _hur_last_attempt < _RETRY_BACKOFF:
            return _hur_cache[1] if _hur_cache else []
        _hur_last_attempt = now
        try:
            r = requests.get(NHC_CURRENT, timeout=15,
                             headers={"User-Agent": "EarthWall/1.0"})
            r.raise_for_status()
            storms = _parse_storms(r.json())
        except Exception:
            return _hur_cache[1] if _hur_cache else []
        _hur_cache = (now, storms)
        _save_hur_cache(storms)
        return storms


# ---- Forecast track / cone (official NHC line, not an individual model) --
#
# CurrentStorms.json only links to shapefile/KMZ downloads for these, never
# GeoJSON - but the same data backing NHC's own interactive map is served
# as GeoJSON from their public ArcGIS MapServer, keyed by the storm's slot
# id ("AT2" etc, the `bin_number` field from _parse_storms). Layer ids are
# resolved by NAME (cached) rather than hardcoded, so this keeps working
# even if NOAA renumbers the service.

_ARCGIS_BASE = ("https://mapservices.weather.noaa.gov/tropical/rest/services/"
                "tropical/NHC_tropical_weather/MapServer")
_TRACK_TTL = 20 * 60          # roughly the advisory cadence
_LAYER_MAP_TTL = 6 * 60 * 60  # the service's layer structure barely changes


def _geo_cache_file(key: str) -> Path:
    safe = key.replace("/", "_").replace(":", "_").replace(" ", "_")
    return CACHE_DIR / f"hazgeo_{safe}.json"


def _load_geo_cache(key: str, ttl: float):
    path = _geo_cache_file(key)
    try:
        if not path.exists():
            return None
        if time.time() - path.stat().st_mtime > ttl:
            return None
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _load_geo_cache_any_age(key: str):
    """Ignores staleness - used as the last-resort fallback when a fresh
    fetch fails, same graceful-degradation philosophy as clouds.py."""
    try:
        with open(_geo_cache_file(key), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _save_geo_cache(key: str, data) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path = _geo_cache_file(key)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except Exception:
        pass


def _load_layer_map() -> dict:
    """{layer name: layer id} for the whole NHC tropical MapServer."""
    key = "arcgis_layers"
    cached = _load_geo_cache(key, _LAYER_MAP_TTL)
    if cached is not None:
        return cached
    try:
        r = requests.get(_ARCGIS_BASE, params={"f": "json"}, timeout=15,
                         headers={"User-Agent": "EarthWall/1.0"})
        r.raise_for_status()
        data = r.json()
        mapping = {l["name"]: l["id"] for l in data.get("layers", [])
                  if "name" in l and "id" in l}
        if mapping:
            _save_geo_cache(key, mapping)
            return mapping
    except Exception:
        pass
    return _load_geo_cache_any_age(key) or {}


def _query_layer_geojson(layer_id: int) -> dict | None:
    try:
        r = requests.get(f"{_ARCGIS_BASE}/{layer_id}/query",
                         params={"where": "1=1", "outFields": "*", "f": "geojson"},
                         timeout=15, headers={"User-Agent": "EarthWall/1.0"})
        r.raise_for_status()
        return r.json()
    except Exception:
        return None


def _fetch_line_layer(bin_number: str, suffix: str,
                       ttl: float | None) -> list[tuple[float, float]]:
    if not bin_number:
        return []
    key = f"line_{bin_number}_{suffix}"
    eff_ttl = _TRACK_TTL if ttl is None else max(0.0, float(ttl))
    cached = _load_geo_cache(key, eff_ttl)
    if cached is not None:
        return [tuple(p) for p in cached]

    layers = _load_layer_map()
    lid = layers.get(f"{bin_number} {suffix}")
    data = _query_layer_geojson(lid) if lid is not None else None
    if data is None:
        stale = _load_geo_cache_any_age(key)
        return [tuple(p) for p in stale] if stale else []

    pts: list[tuple[float, float]] = []
    for feat in data.get("features", []):
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        if gtype == "LineString":
            pts.extend((float(c[0]), float(c[1])) for c in coords if len(c) >= 2)
        elif gtype == "MultiLineString":
            for part in coords:
                pts.extend((float(c[0]), float(c[1])) for c in part if len(c) >= 2)
    _save_geo_cache(key, pts)
    return pts


def fetch_forecast_track(bin_number: str, ttl: float | None = None) -> list[tuple[float, float]]:
    """Official NHC forecast track for one storm - the human forecaster's
    single consensus line (NOT an individual model; see
    fetch_model_tracks for those). [(lon, lat), ...]; empty on failure or
    if the storm has no active forecast (e.g. post-tropical)."""
    return _fetch_line_layer(bin_number, "Forecast Track", ttl)


def fetch_forecast_cone(bin_number: str,
                        ttl: float | None = None) -> list[list[tuple[float, float]]]:
    """Forecast uncertainty cone as a list of polygon rings (each a list
    of (lon, lat) points; normally just one ring). Empty on failure."""
    if not bin_number:
        return []
    key = f"cone_{bin_number}"
    eff_ttl = _TRACK_TTL if ttl is None else max(0.0, float(ttl))
    cached = _load_geo_cache(key, eff_ttl)
    if cached is not None:
        return [[tuple(p) for p in ring] for ring in cached]

    layers = _load_layer_map()
    lid = layers.get(f"{bin_number} Forecast Cone")
    data = _query_layer_geojson(lid) if lid is not None else None
    if data is None:
        stale = _load_geo_cache_any_age(key)
        return [[tuple(p) for p in ring] for ring in stale] if stale else []

    rings: list[list[tuple[float, float]]] = []
    for feat in data.get("features", []):
        geom = feat.get("geometry") or {}
        if geom.get("type") == "Polygon":
            for ring in geom.get("coordinates", []):
                rings.append([(float(c[0]), float(c[1])) for c in ring if len(c) >= 2])
    _save_geo_cache(key, rings)
    return rings


# ---- Individual model forecast tracks ("spaghetti" / noodles) -----------
#
# The official forecast track above is the human forecaster's single
# consensus line. The raw numerical-model guidance behind that call - what
# a real spaghetti plot shows - comes from NHC's public ATCF "aid deck"
# feed instead: one gzipped text file per storm, refreshed every advisory
# cycle, carrying every model's own track. ECMWF's deterministic run is
# NOT in here (NHC doesn't publicly redistribute it - a licensing
# restriction, not an oversight on our end), which is why it's absent from
# the choices below and from most public spaghetti plots.
ATCF_URL = "https://ftp.nhc.noaa.gov/atcf/aid_public/a{storm_id}.dat.gz"
_MODEL_TTL = 20 * 60

# (technique id, display label) for the core operational dynamical models -
# the standard "spaghetti plot" set. Consensus/statistical/ensemble-member
# aids (TVCN, SHIP, the 30 GEFS perturbations, ...) are deliberately left
# out by default to keep the map readable; NHC's own single-line forecast
# is drawn separately via fetch_forecast_track.
MODEL_TRACK_CHOICES = [
    ("AVNO", "GFS (US)"),
    ("UKX", "UKMET (UK)"),
    ("CMC", "Canadian (CMC)"),
    ("HWRF", "HWRF (regional)"),
    ("HMON", "HMON (regional)"),
    ("NVGM", "NAVGEM (US Navy)"),
]
DEFAULT_MODEL_IDS = [m for m, _ in MODEL_TRACK_CHOICES]
_ALL_KNOWN_MODEL_IDS = set(DEFAULT_MODEL_IDS)

# Fixed per-model colours so the same model always reads as the same
# colour across storms and renders (not randomised per run).
MODEL_COLORS = {
    "AVNO": (0, 200, 255),
    "UKX": (255, 120, 255),
    "CMC": (255, 210, 60),
    "HWRF": (120, 255, 120),
    "HMON": (255, 140, 60),
    "NVGM": (200, 160, 255),
}


def _parse_atcf_latlon(v: str) -> float | None:
    """ATCF encodes coordinates as tenths of a degree with no decimal
    point plus a hemisphere letter, e.g. '260N' -> 26.0, '836W' -> -83.6."""
    v = v.strip()
    if not v:
        return None
    try:
        sign = -1.0 if v[-1] in "SW" else 1.0
        return sign * float(v[:-1]) / 10.0
    except (ValueError, IndexError):
        return None


def _parse_model_tracks(raw_text: str,
                        model_ids: set) -> dict[str, list[tuple[float, float]]]:
    """Parse an ATCF a-deck file into {model_id: [(lon, lat), ...]}.

    The file accumulates every advisory cycle for the whole storm, and
    models don't all issue at the same synoptic hour (regional/ensemble
    runs especially lag the main cycle) - so each requested model uses
    ITS OWN most recent cycle rather than requiring one shared timestamp.
    Only tau >= 0 (forecast) points are kept; negative tau rows are
    analysis/best-track fixes, not guidance."""
    rows: dict[str, list[tuple[str, int, float, float]]] = {}
    for line in raw_text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 8:
            continue
        tech = parts[4]
        if tech not in model_ids:
            continue
        warntime = parts[2]
        try:
            tau = int(parts[5])
        except ValueError:
            continue
        if tau < 0:
            continue
        lat = _parse_atcf_latlon(parts[6])
        lon = _parse_atcf_latlon(parts[7])
        if lat is None or lon is None:
            continue
        rows.setdefault(tech, []).append((warntime, tau, lat, lon))

    tracks: dict[str, list[tuple[float, float]]] = {}
    for tech, pts in rows.items():
        latest = max(p[0] for p in pts)
        seen_tau = set()
        track: list[tuple[float, float]] = []
        for wt, tau, lat, lon in sorted(
                (p for p in pts if p[0] == latest), key=lambda p: p[1]):
            if tau in seen_tau:
                continue  # duplicate row for a different wind-radii quadrant
            seen_tau.add(tau)
            track.append((lon, lat))
        if len(track) >= 2:
            tracks[tech] = track
    return tracks


def fetch_model_tracks(storm_id: str, model_ids: list | None = None,
                       ttl: float | None = None) -> dict[str, list[tuple[float, float]]]:
    """Individual numerical-model forecast tracks ("noodles") for one
    storm, keyed by technique id (see MODEL_TRACK_CHOICES). `storm_id` is
    the `id` field from get_hurricanes() (e.g. "al022026"). Returns
    {} on any failure; never raises."""
    if not storm_id:
        return {}
    wanted = set(model_ids) if model_ids else set(DEFAULT_MODEL_IDS)
    key = f"models_{storm_id}"
    eff_ttl = _MODEL_TTL if ttl is None else max(0.0, float(ttl))

    cached = _load_geo_cache(key, eff_ttl)
    if cached is None:
        try:
            url = ATCF_URL.format(storm_id=storm_id)
            r = requests.get(url, timeout=20, headers={"User-Agent": "EarthWall/1.0"})
            r.raise_for_status()
            raw = gzip.decompress(r.content).decode("ascii", errors="replace")
            # Parse every model we know how to offer (not just the ones
            # currently checked) so toggling a checkbox on/off never needs
            # a re-download within the cache window.
            parsed = _parse_model_tracks(raw, _ALL_KNOWN_MODEL_IDS)
            _save_geo_cache(key, parsed)
            cached = parsed
        except Exception:
            cached = _load_geo_cache_any_age(key) or {}

    return {m: [tuple(p) for p in pts] for m, pts in cached.items() if m in wanted}


# ---- Convenience: fetch everything a render needs in one call -----------

def fetch_hazards(settings: dict) -> tuple[list | None, list | None]:
    """Fetch earthquakes and hurricanes per the user's hazard settings,
    including per-storm forecast track/cone/model-track geometry for
    whichever overlays are switched on in `hazard_style`.

    The one entry point every caller that wants hazard data should use -
    the render worker, the background data refresher, and the Advanced
    Graphics benchmark all call this so they fetch (and time, in the
    benchmark's case) the exact same thing. Lives here rather than in a
    GUI module so it stays usable from the plain-Python CLI/daemon
    without pulling in PySide6.

    Best-effort throughout: any failure degrades to `None`/an empty list
    for that layer rather than raising, matching this module's own
    quiet-failure contract. Safe to call from a background thread."""
    earthquakes = None
    if settings.get("show_earthquakes"):
        try:
            scan_min = settings.get("hazard_scan_minutes", 30)
            earthquakes = get_earthquakes(
                settings.get("earthquake_min_mag", 4.5),
                settings.get("earthquake_period", "week"),
                ttl=max(1, int(scan_min)) * 60,
            )
        except Exception:
            earthquakes = None

    hurricanes = None
    if settings.get("show_hurricanes"):
        try:
            scan_min = settings.get("hazard_scan_minutes", 30)
            ttl = max(1, int(scan_min)) * 60
            hurricanes = get_hurricanes(ttl=ttl)
            hstyle = settings.get("hazard_style") or {}
            show_track = hstyle.get("hur_show_track", True)
            show_cone = hstyle.get("hur_show_cone", False)
            show_models = hstyle.get("hur_show_models", False)
            model_ids = hstyle.get("hur_model_ids") or DEFAULT_MODEL_IDS

            # Attach forecast track/cone/model-track geometry per storm -
            # each fetch is independently best-effort so one storm's
            # failure never drops the others or the markers themselves.
            #
            # These are plain, unlocked `requests.get()` calls (unlike
            # get_earthquakes/get_hurricanes, which hold a lock for their
            # whole fetch) writing to a per-storm, per-kind cache key, so
            # up to 3 fetches per storm are safe to fire concurrently.
            # Fetched one at a time, a stale-cache moment during hurricane
            # season (several active storms, each needing track+cone+
            # models) can chain 10-20s timeouts into a minute-plus stall.
            # A thread pool cuts that worst case down to roughly the
            # single slowest fetch instead of their sum.
            def _fetch_one(storm: dict, kind: str) -> None:
                try:
                    if kind == "track":
                        storm["_track_points"] = fetch_forecast_track(
                            storm.get("bin_number"), ttl=ttl)
                    elif kind == "cone":
                        storm["_cone_rings"] = fetch_forecast_cone(
                            storm.get("bin_number"), ttl=ttl)
                    else:  # "models"
                        storm["_model_tracks"] = fetch_model_tracks(
                            storm.get("id"), model_ids, ttl=ttl)
                except Exception:
                    pass

            tasks = []
            for storm in hurricanes or []:
                if not storm.get("bin_number"):
                    continue
                if show_track:
                    tasks.append((storm, "track"))
                if show_cone:
                    tasks.append((storm, "cone"))
                if show_models:
                    tasks.append((storm, "models"))
            if tasks:
                with ThreadPoolExecutor(max_workers=min(8, len(tasks))) as pool:
                    futures = [pool.submit(_fetch_one, s, k) for s, k in tasks]
                    for f in futures:
                        f.result()
        except Exception:
            hurricanes = None

    return earthquakes, hurricanes
