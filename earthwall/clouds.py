"""
Optional live cloud overlay. Fetches a near-real-time global cloud map
(updated every 3 hours) from a free public service that composites
satellite data - see https://github.com/matteason/live-cloud-maps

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


def cloud_data_age_seconds() -> float | None:
    """Age of the cached cloud layer in seconds (time since it was last
    downloaded), or None if nothing has been fetched yet. Used by the GUI
    to show how current the cloud overlay is."""
    try:
        if CACHE_PATH.exists():
            return max(0.0, time.time() - CACHE_PATH.stat().st_mtime)
    except OSError:
        pass
    return None


def get_cloud_layer(timeout: float = 6.0, force: bool = False,
                    max_age: float = CACHE_MAX_AGE,
                    check_newer: bool = False) -> Image.Image | None:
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
