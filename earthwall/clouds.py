"""
Optional live cloud overlay, from one of two sources:

  "noaa"   built here from NOAA's hourly satellite mosaic - see cloudgen.py.
  "ready"  a finished global cloud map (updated every 3 hours, when it is)
           from a free public service that composites satellite data - see
           https://github.com/matteason/live-cloud-maps. Also the backup
           whenever "noaa" can't be reached or built.

Robustness rules, learned the hard way:

1. Once we've EVER had a cloud layer, never render without one - a failed
   refresh returns the last known good layer instead of None. Clouds
   silently blinking in and out between wallpaper updates (because one
   fetch happened to time out) looks like a bug to the user, and it was.
2. The preview worker and the full-resolution worker run on separate
   threads and can both want clouds at the same moment. All fetch/cache
   work is serialized behind a lock so we never download twice
   concurrently or, worse, interleave two writes into the cache file.
3. The disk cache is written atomically (temp file + os.replace), so a
   crash or a concurrent reader can never observe a half-written PNG.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
from io import BytesIO
from pathlib import Path

import requests
from PIL import Image

CLOUD_URL = "https://clouds.matteason.co.uk/images/4096x2048/clouds-alpha.png"
CACHE_PATH = Path.home() / ".cache" / "earthwall" / "clouds-alpha.png"
# The cached image's ETag (the server's content fingerprint), stored next
# to it. The cloud host (Cloudflare-fronted) supports conditional GET: a
# request carrying If-None-Match with this value answers 304 with an
# empty body when the image hasn't changed (~1 KB round trip vs the
# ~7 MB file), and delivers the new image in the very same request when
# it has. It sends no Last-Modified date - the ETag is the only
# freshness signal, which is all we need.
_META_PATH = CACHE_PATH.with_name(CACHE_PATH.name + ".meta.json")
CACHE_MAX_AGE = 3 * 60 * 60  # the source updates every 3 hours, matches that

_lock = threading.Lock()
_last_good: Image.Image | None = None
_last_attempt: float = 0.0
_RETRY_BACKOFF = 120  # after a failed fetch, don't hammer the server again for 2 min

# --- "noaa" source -------------------------------------------------------
NOAA_PATH = CACHE_PATH.with_name("clouds-noaa.png")
_NOAA_META_PATH = NOAA_PATH.with_name(NOAA_PATH.name + ".meta.json")
# An hour's pictures are published ~40 minutes after it, so a newer hour
# can't exist until the one we have is about this old.
_NOAA_NEXT_AFTER = 98 * 60
_NOAA_RETRY = 5 * 60
_NOAA_TOO_OLD = 12 * 60 * 60  # after this long without news, try the backup

_noaa_lock = threading.Lock()        # guards the _noaa_* values, held briefly
_noaa_build_lock = threading.Lock()  # one build at a time (seconds to a minute)
_noaa_layer: Image.Image | None = None
_noaa_hour: float | None = None      # the time the satellites took it (epoch)
_noaa_attempt: float = 0.0
_showing = "ready"                   # source of the layer last handed out


def _noaa_cached() -> tuple[Image.Image | None, float | None]:
    global _noaa_layer, _noaa_hour
    with _noaa_lock:
        if _noaa_layer is None:
            try:
                hour = float(json.loads(_NOAA_META_PATH.read_text())["hour"])
                with Image.open(NOAA_PATH) as im:
                    _noaa_layer = im.convert("RGBA")
                _noaa_hour = hour
            except Exception:
                pass
        return _noaa_layer, _noaa_hour


def _noaa_refresh(have: float | None) -> None:
    """Build the newest published hour if we don't have it. Raises on any
    failure; the caller keeps what it had."""
    global _noaa_layer, _noaa_hour
    from . import cloudgen
    when = cloudgen.latest_time()
    hour = when.timestamp()
    if have is not None and hour <= have:
        return
    layer = cloudgen.build(when)
    NOAA_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Real view's process may be doing the same (realview.py).
    tmp = NOAA_PATH.with_name(f"{NOAA_PATH.name}.{os.getpid()}.tmp")
    layer.save(tmp, "PNG", compress_level=3)
    os.replace(tmp, NOAA_PATH)
    _NOAA_META_PATH.write_text(json.dumps({"hour": hour}))
    with _noaa_lock:
        _noaa_layer, _noaa_hour = layer, hour


def _noaa_get(force: bool, max_age: float, check_newer: bool,
              cached_only: bool) -> tuple[Image.Image | None, float | None]:
    global _noaa_attempt
    layer, hour = _noaa_cached()
    if cached_only:
        return layer, hour
    now = time.time()
    wait = _NOAA_NEXT_AFTER if check_newer else max(_NOAA_NEXT_AFTER, max_age)
    if not force and hour is not None and now - hour < wait:
        return layer, hour
    if not force and now - _noaa_attempt < _NOAA_RETRY:
        return layer, hour
    # Someone else already building? Use what there is rather than queue up.
    if not _noaa_build_lock.acquire(blocking=layer is None):
        return layer, hour
    try:
        layer, hour = _noaa_cached()  # may have changed while we waited
        if force or time.time() - _noaa_attempt >= _NOAA_RETRY:
            _noaa_attempt = time.time()
            _noaa_refresh(hour)
    except Exception as e:  # offline, NOAA down, h5py missing...
        _log_failure(e)
    finally:
        _noaa_build_lock.release()
    return _noaa_cached()


def _log_failure(e: Exception) -> None:
    """The last failure, for whoever wonders why the clouds are old."""
    try:
        NOAA_PATH.with_name("clouds-noaa-error.txt").write_text(
            f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {type(e).__name__}: {e}\n")
    except OSError:
        pass


def _load_cache() -> Image.Image | None:
    try:
        return Image.open(CACHE_PATH).convert("RGBA")
    except Exception:
        return None


def _cached_etag() -> str | None:
    try:
        import json
        return json.loads(_META_PATH.read_text()).get("etag") or None
    except Exception:
        return None


def _save_cache_atomic(raw_bytes: bytes, etag: str | None = None) -> None:
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE_PATH.with_name(CACHE_PATH.name + ".tmp")
    tmp.write_bytes(raw_bytes)
    os.replace(tmp, CACHE_PATH)
    try:
        import json
        if etag:
            _META_PATH.write_text(json.dumps({"etag": etag}))
        else:
            _META_PATH.unlink(missing_ok=True)
    except Exception:
        pass  # metadata is an optimisation only, never worth failing over


def cloud_source_showing() -> str:
    """"noaa" or "ready": where the layer last handed out came from."""
    return _showing


def cloud_data_age_seconds() -> float | None:
    """How old the clouds on screen are, in seconds: time since the
    satellites took them ("noaa"), or since the last download ("ready",
    which doesn't say when its picture was made). None if nothing has been
    fetched yet. Used by the GUI to show how current the overlay is."""
    if _showing == "noaa" and _noaa_hour is not None:
        return max(0.0, time.time() - _noaa_hour)
    try:
        if CACHE_PATH.exists():
            return max(0.0, time.time() - CACHE_PATH.stat().st_mtime)
    except OSError:
        pass
    return None


def get_cloud_layer(timeout: float = 6.0, force: bool = False,
                    max_age: float = CACHE_MAX_AGE,
                    check_newer: bool = False, source: str = "noaa",
                    cached_only: bool = False) -> Image.Image | None:
    """The cloud layer from the chosen source ("noaa" or "ready", see the
    top of this file), falling back from the first to the second.

    With "noaa" this can take a minute the first time (it downloads the
    clear-sky history) and ~10 s once an hour. `cached_only` never touches
    the network. The rest is as in _get_ready_layer; a newer "noaa" picture
    exists at most once an hour, so `max_age` below that changes nothing."""
    global _showing
    if source == "noaa":
        layer, hour = _noaa_get(force, max_age, check_newer, cached_only)
        old = hour is None or time.time() - hour > _NOAA_TOO_OLD
        if layer is not None and (cached_only or not old):
            _showing = "noaa"
            return layer
        if cached_only:
            return _last_good or _load_cache()
        backup = _get_ready_layer(timeout, force, max_age, check_newer)
        try:
            fetched = CACHE_PATH.stat().st_mtime
        except OSError:
            fetched = 0.0
        if layer is not None and (backup is None or fetched < hour):
            _showing = "noaa"  # the backup is older still
            return layer
        _showing = "ready"
        return backup
    if cached_only:
        return _last_good or _load_cache()
    _showing = "ready"
    return _get_ready_layer(timeout, force, max_age, check_newer)


def _get_ready_layer(timeout: float, force: bool, max_age: float,
                     check_newer: bool) -> Image.Image | None:
    """Return an RGBA cloud layer (white clouds, transparent elsewhere).

    Returns the freshest layer available, falling back through: fresh disk
    cache -> newly fetched -> in-memory last-known-good -> stale disk
    cache -> None (only ever None if clouds have never been available).

    `force` skips the still-fresh cache and the retry backoff to
    re-download now (the GUI's "download clouds now" button); `max_age`
    is how old the cache may get before a refresh is attempted (the
    source itself updates every ~3 hours, so smaller values just retry
    sooner after an outage). `check_newer` asks the server on EVERY call
    whether the image changed, even while the cache is still fresh - a
    conditional request against the stored ETag costs ~1 KB when the
    answer is "no" (304) and downloads the new image in that same request
    when it's "yes", so clouds update the moment the source publishes
    instead of when the cache happens to expire."""
    global _last_good, _last_attempt

    with _lock:
        cache_is_fresh = False
        if CACHE_PATH.exists() and not force:
            age = time.time() - CACHE_PATH.stat().st_mtime
            cache_is_fresh = age < max_age
            if cache_is_fresh and not check_newer:
                cached = _load_cache()
                if cached is not None:
                    _last_good = cached
                    return _last_good

        # Ask the network - unless we failed very recently (avoids a
        # 6-second timeout stalling every render while offline, and rate-
        # limits the check_newer probes to one per backoff window). The
        # request is conditional whenever we have a cached copy with a
        # known ETag: 304 = unchanged, anything else = new data.
        now = time.time()
        if force or now - _last_attempt >= _RETRY_BACKOFF:
            _last_attempt = now
            try:
                headers = {}
                etag = None if force else _cached_etag()
                if etag and CACHE_PATH.exists():
                    headers["If-None-Match"] = etag
                resp = requests.get(CLOUD_URL, timeout=timeout, headers=headers)
                if resp.status_code == 304:
                    # Server copy unchanged: the cache IS the latest data,
                    # however old its download date.
                    cached = _load_cache()
                    if cached is not None:
                        _last_good = cached
                        return _last_good
                else:
                    resp.raise_for_status()
                    img = Image.open(BytesIO(resp.content)).convert("RGBA")
                    _save_cache_atomic(resp.content, resp.headers.get("ETag"))
                    _last_good = img
                    return _last_good
            except Exception:
                pass  # fall through to the fallbacks below

        # Refresh failed or skipped: a still-fresh cache, then last known
        # good, beats nothing.
        if _last_good is not None:
            return _last_good

        # Cold start with no network: even a stale cache is better than
        # clouds flickering off.
        stale = _load_cache()
        if stale is not None:
            _last_good = stale
        return _last_good
