"""
Renders a single equirectangular Earth wallpaper frame: day map and night
(city-lights) map blended together along the real-time day/night
terminator, with optional labeled markers for chosen cities, an optional
live cloud layer, and support for re-centering the map on any longitude.
"""
from __future__ import annotations

import math
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFilter, ImageFont

from .sun import subsolar_point
from .moon import moon_phase, sublunar_point, illuminated_fraction
from . import hazards as hazards_module
from . import maps as maps_module
from . import planets as planets_module
from . import projections as projections_module

# Two knobs governing every _parallel_* helper below:
#
# - CHUNK size (_TARGET_ROWS_PER_CHUNK, _parallel_apply/_parallel_resize
#   only): how finely the row range gets split, sized so one chunk stays
#   well under ~100ms on this box's measured per-row costs, independent
#   of how many threads end up running it. Free to do here: neither pure
#   per-pixel numpy math nor an exact resize() (see _parallel_resize's
#   `box` trick) does any extra work at a chunk boundary, so splitting
#   finer than the worker count costs nothing but a little thread-pool
#   bookkeeping (confirmed: wall time was flat across 16/40/108 chunks on
#   16 workers for the day/night composite math).
#
#   _parallel_filter does NOT use this - a spatial filter re-processes
#   `pad` extra rows of context at every chunk edge, so that cost grows
#   with chunk count in a way the other two don't. There, chunk count is
#   capped at the worker count instead (one chunk per thread, no more) -
#   see that function's docstring for the measurements behind that.
#
# - WORKER count (_DEFAULT_MAX_WORKERS, overridable per call): how many
#   chunks are allowed to run AT ONCE - i.e. a "max CPU usage" throttle.
#   Set it low and the same chunks queue up and run a few at a time
#   instead of flooding every core; wall time goes up accordingly, which
#   is the whole point of a usage cap. Defaults to min(os.cpu_count(),
#   16) - this project's own benchmarking found diminishing (then
#   slightly negative) returns pushing a thread pool much past ~16-24
#   workers for this kind of row-banded image work.
_TARGET_ROWS_PER_CHUNK = 40
_MAX_CHUNKS = 256  # sanity ceiling regardless of image height
_DEFAULT_MAX_WORKERS = min(os.cpu_count() or 1, 16)


def _chunk_bounds(height: int, target_rows: int) -> list[tuple[int, int]]:
    n = max(1, min(height // target_rows, _MAX_CHUNKS))
    return [(i * height // n, (i + 1) * height // n) for i in range(n)]


def _parallel_apply(height: int, fn, max_workers: int | None = None):
    """Split the row range [0, height) into small row-band chunks (sized
    by _TARGET_ROWS_PER_CHUNK, NOT by the worker count - see the module-
    level comment above) and run fn(lo, hi) -> np.ndarray for each,
    concatenating the results back in row order.

    `max_workers` caps how many chunks run at once (default
    _DEFAULT_MAX_WORKERS); it does not change how many chunks exist, so
    lowering it trades wall time for lower peak CPU usage rather than
    changing job granularity.

    Every step in the day/night compositing math (mask, blend, twilight
    glow, moon glow) is purely per-pixel - no row depends on any other
    row - so splitting by row band is exact, not an approximation: the
    result is bit-identical to running fn(0, height) directly. This is a
    real wall-clock win, not just theoretical: numpy's large elementwise
    ufuncs (multiply, power, clip, trig, ...) release the GIL while they
    run, so chunks genuinely execute in parallel across cores instead of
    fighting over one. Falls back to a single unthreaded call for small
    heights, where thread startup would cost more than it saves."""
    if height < 256:
        return fn(0, height)
    bounds = _chunk_bounds(height, _TARGET_ROWS_PER_CHUNK)
    workers = max(1, min(max_workers or _DEFAULT_MAX_WORKERS, len(bounds)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        bands = list(ex.map(lambda b: fn(*b), bounds))
    return np.concatenate(bands, axis=0)


def _parallel_resize(img: Image.Image, size: tuple[int, int], resample,
                     max_workers: int | None = None) -> Image.Image:
    """Resize `img` to `size`, split into small row-band chunks run on
    separate threads (see the module-level comment above for how chunk
    count vs. `max_workers` are chosen independently) - Pillow's resize
    releases the GIL for the actual C resampling work, so this is a real
    multi-core win, not just theoretical.

    Exact, not approximate: `Image.resize` accepts a `box` (a region of
    the SOURCE, in source coordinates, floats allowed) that maps to the
    full requested `size` - so asking for size=(w, band_height) with
    box=(0, band_top_in_src_coords, src_w, band_bottom_in_src_coords)
    produces precisely the pixels that band would have had in one
    unbanded resize() call, filter kernel and all. Verified bit-identical
    (max abs diff 0) against a plain resize() across lanczos/bilinear/
    bicubic/nearest and both up- and down-sampling before shipping this."""
    dst_w, dst_h = size
    if dst_h < 256:
        return img.resize(size, resample)
    src_w, src_h = img.size
    bounds = _chunk_bounds(dst_h, _TARGET_ROWS_PER_CHUNK)
    workers = max(1, min(max_workers or _DEFAULT_MAX_WORKERS, len(bounds)))

    def do_band(lo: int, hi: int) -> Image.Image:
        box = (0.0, lo * src_h / dst_h, float(src_w), hi * src_h / dst_h)
        return img.resize((dst_w, hi - lo), resample, box=box)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        bands = list(ex.map(lambda b: do_band(*b), bounds))

    out = Image.new(img.mode, size)
    y = 0
    for band in bands:
        out.paste(band, (0, y))
        y += band.size[1]
    return out


def _parallel_filter(img: Image.Image, filt: "ImageFilter.Filter",
                     pad: int, max_workers: int | None = None) -> Image.Image:
    """Apply a spatial PIL filter (e.g. UnsharpMask) split into row-band
    chunks on separate threads - same GIL-release win as _parallel_resize.

    Unlike _parallel_apply/_parallel_resize, chunk count here is capped at
    the worker count instead of sized independently for a small-per-job
    target: a convolution-style filter needs `pad` extra rows of context
    re-filtered on both edges of every chunk (to trim back to its exact
    target rows below), and that repeated-edge cost compounds with chunk
    count in a way plain per-pixel numpy math or an exact resize() don't.
    Measured on this box (UnsharpMask(radius=1.5), 4320-row composite,
    16 threads): capping at exactly one chunk per worker (270 rows/chunk,
    ~250ms/job) beat both a smaller 8-chunk split (fewer, bigger chunks)
    AND a ~100ms-per-job-sized ~108-chunk split on wall time, while
    burning ~35% less total CPU than the fine-grained split. So: more
    chunks than there are threads to run them buys nothing here (they'd
    just queue) while still paying the repeated-edge cost - one chunk per
    available worker is the actual sweet spot for this specific op.

    Otherwise exact, not approximate: each chunk is cropped with `pad`
    extra rows of context on both sides, filtered, then trimmed back to
    its exact target rows, which reproduces the unbanded filter() result
    bit-for-bit as long as `pad` covers the filter's real support radius
    (verified against an unbanded filter() call for UnsharpMask(
    radius=1.5) with pad=12, ~8x the blur radius - generous headroom over
    the kernel's actual falloff)."""
    w, h = img.size
    if h < 256:
        return img.filter(filt)
    workers = max(1, min(max_workers or _DEFAULT_MAX_WORKERS, h))
    bounds = [(i * h // workers, (i + 1) * h // workers) for i in range(workers)]

    def do_band(lo: int, hi: int) -> Image.Image:
        plo, phi = max(0, lo - pad), min(h, hi + pad)
        cropped = img.crop((0, plo, w, phi)).filter(filt)
        return cropped.crop((0, lo - plo, w, lo - plo + (hi - lo)))

    with ThreadPoolExecutor(max_workers=workers) as ex:
        bands = list(ex.map(lambda b: do_band(*b), bounds))

    out = Image.new(img.mode, (w, h))
    y = 0
    for band in bands:
        out.paste(band, (0, y))
        y += band.size[1]
    return out


# Decoding the source JPEGs (5400x2700 + 3600x1800) is a fixed cost on
# every render regardless of the requested output size. Since the same
# map set is typically re-rendered many times in a row (auto-update timer,
# a burst of preview renders while tweaking settings), keep the decoded
# originals in memory rather than re-reading and re-decoding from disk
# every time. Safe to keep unbounded in practice - there are only ever a
# handful of map sets, and they're a few MB each once decoded.
_MAP_CACHE: dict[str, tuple[Image.Image, Image.Image]] = {}


def _load_maps(map_id: str) -> tuple[Image.Image, Image.Image]:
    if map_id in _MAP_CACHE:
        return _MAP_CACHE[map_id]

    map_id, entry = _resolve_entry(map_id)
    if map_id in _MAP_CACHE:
        return _MAP_CACHE[map_id]
    if entry.get("live"):  # replaced all the time: never kept
        return (Image.open(entry["day_path"]).convert("RGB"),
                Image.open(entry["night_path"]).convert("RGB"))

    day = Image.open(entry["day_path"]).convert("RGB")
    night = Image.open(entry["night_path"]).convert("RGB")
    if night.size != day.size:
        night = night.resize(day.size, Image.LANCZOS)

    _MAP_CACHE[map_id] = (day, night)
    return day, night


# LANCZOS-downsampling a large source to the working size is itself
# expensive enough to notice on every render, so resized copies are
# cached too, keyed by (map_id, working size). A handful of entries
# covers the sizes actually in play (preview + wallpaper).
_RESIZED_CACHE: dict[tuple[str, int, int], tuple[Image.Image, Image.Image]] = {}
_RESIZED_CACHE_MAX = 6

# Resized working copies also persist to disk, so the first render after
# a (re)start doesn't have to decode + LANCZOS the full-size sources
# again - it loads the exact working-size JPEGs from the last run.
_SCALED_DIR = Path.home() / ".cache" / "earthwall" / "scaled"

RESIZE_FILTERS = {"lanczos": Image.LANCZOS, "bicubic": Image.BICUBIC,
                  "bilinear": Image.BILINEAR, "box": Image.BOX}


def _resolve_entry(map_id: str) -> tuple[str, dict]:
    available = maps_module.list_map_sets()
    if not available:
        # Fresh checkout with no imagery - downloaded, not shipped.
        raise RuntimeError(
            "No map images installed. Download the built-in maps from the "
            "Maps tab (or run tools/fetch_hires_maps.py).")
    if map_id not in available:
        map_id = next(iter(available))
    map_id = available[map_id].get("stand_in") or map_id
    return map_id, available[map_id]


def _store_resized(key, pair) -> None:
    while len(_RESIZED_CACHE) >= _RESIZED_CACHE_MAX:
        _RESIZED_CACHE.pop(next(iter(_RESIZED_CACHE)))
    _RESIZED_CACHE[key] = pair


def _scaled_paths(map_id: str, entry: dict, eq_w: int, eq_h: int,
                  filter_name: str) -> tuple[Path, Path]:
    """Disk-cache filenames keyed on source mtime (stale after the map is
    re-downloaded) and the resize filter."""
    try:
        stamp = int(Path(entry["day_path"]).stat().st_mtime)
    except OSError:
        stamp = 0
    base = f"{map_id}_{eq_w}x{eq_h}_{filter_name}_{stamp}"
    return _SCALED_DIR / f"{base}_day.jpg", _SCALED_DIR / f"{base}_night.jpg"


def _load_maps_at(map_id: str, eq_w: int, eq_h: int,
                  cap_to_source: bool = False,
                  filter_name: str = "lanczos",
                  max_workers: int | None = None) -> tuple[Image.Image, Image.Image]:
    """Day/night pair resized to exactly (eq_w, eq_h), with in-memory and
    on-disk caches of the resized copies. `cap_to_source` refuses to
    upsample past the source's own resolution (the projection warp would
    just be magnifying invented pixels)."""
    map_id, entry = _resolve_entry(map_id)
    if cap_to_source:
        # Header-only read - no decode.
        with Image.open(entry["day_path"]) as probe:
            src_w = probe.size[0]
        if eq_w > src_w:
            eq_w, eq_h = src_w, src_w // 2

    key = (map_id, eq_w, eq_h)
    if entry.get("live"):
        # Real view: a new picture every half hour or so. Only the newest
        # one's resized copies are worth keeping, and none on disk.
        key += (Path(entry["day_path"]).stat().st_mtime_ns,)
        for old in [k for k in _RESIZED_CACHE if k[0] == map_id and k[3:] != key[3:]]:
            _RESIZED_CACHE.pop(old, None)
        if key not in _RESIZED_CACHE:
            _store_resized(key, tuple(
                _parallel_resize(im, (eq_w, eq_h),
                                 RESIZE_FILTERS.get(filter_name, Image.LANCZOS),
                                 max_workers)
                if im.size != (eq_w, eq_h) else im
                for im in _load_maps(map_id)))
        return _RESIZED_CACHE[key]
    if key in _RESIZED_CACHE:
        return _RESIZED_CACHE[key]

    day_p, night_p = _scaled_paths(map_id, entry, eq_w, eq_h, filter_name)
    if day_p.exists() and night_p.exists():
        try:
            pair = (Image.open(day_p).convert("RGB"),
                    Image.open(night_p).convert("RGB"))
        except Exception:
            pair = None
        if pair and pair[0].size == (eq_w, eq_h):
            _store_resized(key, pair)
            return pair

    resample = RESIZE_FILTERS.get(filter_name, Image.LANCZOS)
    day, night = _load_maps(map_id)
    if day.size != (eq_w, eq_h):
        day = _parallel_resize(day, (eq_w, eq_h), resample, max_workers)
        night = _parallel_resize(night, (eq_w, eq_h), resample, max_workers)
    _store_resized(key, (day, night))
    try:
        _SCALED_DIR.mkdir(parents=True, exist_ok=True)
        # Drop copies made from an older source file (the map was
        # re-downloaded); other working sizes of the current source stay.
        stamp = day_p.stem.split("_")[-2]
        for old in _SCALED_DIR.glob(f"{map_id}_*"):
            if old.stem.split("_")[-2] != stamp:
                old.unlink(missing_ok=True)
        day.save(day_p, quality=90)
        night.save(night_p, quality=90)
    except OSError:
        pass  # disk cache is best-effort only
    return day, night


def invalidate_map_cache(map_id: str | None = None) -> None:
    """Drop cached decoded map(s) - call after deleting a map set so a
    stale copy doesn't linger in memory needlessly."""
    if map_id is None:
        _MAP_CACHE.clear()
        _RESIZED_CACHE.clear()
    else:
        _MAP_CACHE.pop(map_id, None)
        for key in [k for k in _RESIZED_CACHE if k[0] == map_id]:
            _RESIZED_CACHE.pop(key, None)


def _roll_longitude(img: Image.Image, center_lon: float) -> Image.Image:
    """Shift an equirectangular image horizontally so `center_lon` sits in
    the middle of the frame, wrapping around the edges. center_lon=0 is a
    no-op (the standard Prime-Meridian-centered layout)."""
    if center_lon == 0:
        return img
    w, h = img.size
    shift_px = int(round((center_lon / 360.0) * w))
    arr = np.asarray(img)
    rolled = np.roll(arr, -shift_px, axis=1)
    return Image.fromarray(rolled)


def _roll_array_longitude(arr: np.ndarray, center_lon: float, width: int) -> np.ndarray:
    if center_lon == 0:
        return arr
    shift_px = int(round((center_lon / 360.0) * width))
    return np.roll(arr, -shift_px, axis=1)


def _day_night_mask(width: int, height: int, sub_lat: float, sub_lon: float,
                     twilight_width_deg: float,
                     max_workers: int | None = None) -> np.ndarray:
    # Deliberately independent of center_lon: this mask is applied to the
    # day/night source images in their original (pre-roll) pixel layout,
    # where pixel j always represents true longitude -180 + j/width*360
    # regardless of how the final image will later be re-centered. The
    # re-centering itself happens afterwards via _roll_longitude on the
    # already-correctly-blended composite - mixing the two would shift
    # the terminator to the wrong place (and it did, until this fix).
    lons = np.linspace(-180, 180, width, endpoint=False) + 180 / width
    # Pixel-center latitudes: row i spans from (90 - i*180/h) down, so its
    # center is that minus half a row height.
    lats = np.linspace(90, -90, height, endpoint=False) - 90.0 / height

    sub_lat_r = math.radians(sub_lat)
    sub_lon_r = math.radians(sub_lon)

    # The zenith-angle formula is separable in lat and lon, so sin/cos only
    # need to run once per row and once per column (O(h+w) transcendental
    # calls) and combine by broadcasting - not once per PIXEL via a full
    # 2D meshgrid (O(h*w), the same row/column trig value recomputed
    # width/height times over). At a large zoomed-in intermediate (a
    # multi-thousand-pixel-tall composite isn't unusual with high zoom)
    # the meshgrid version alone took multiple seconds; this is the same
    # math, just not redone redundantly.
    lat_r = np.radians(lats)
    lon_r = np.radians(lons)
    cos_dlon = np.cos(lon_r - sub_lon_r)[None, :]
    half_width = math.sin(math.radians(twilight_width_deg))
    sin_sub_lat = math.sin(sub_lat_r)
    cos_sub_lat = math.cos(sub_lat_r)

    # Each row band only needs its own slice of lat_r - the lon-derived
    # cos_dlon row is shared read-only across bands (cheap, computed once
    # above). Rows are fully independent, so this split is exact (see
    # _parallel_apply's docstring), not an approximation.
    def band(lo: int, hi: int) -> np.ndarray:
        sin_lat = np.sin(lat_r[lo:hi])[:, None]
        cos_lat = np.cos(lat_r[lo:hi])[:, None]
        cos_zenith = sin_lat * sin_sub_lat + cos_lat * cos_sub_lat * cos_dlon
        mask = np.clip((cos_zenith + half_width) / (2 * half_width), 0.0, 1.0)
        mask = mask * mask * (3 - 2 * mask)
        return mask.astype(np.float32)

    return _parallel_apply(height, band, max_workers)


def _composite_day_night(day_img: Image.Image, night_img: Image.Image,
                          sub_lat: float, sub_lon: float,
                          twilight_width_deg: float,
                          night_darkness: float = 0.85,
                          twilight_glow: bool = False,
                          night_light_brightness: float = 1.0,
                          moon_lat: float | None = None,
                          moon_lon: float | None = None,
                          moon_illum: float = 0.0,
                          moon_glow_intensity: float = 0.0,
                          mask: np.ndarray | None = None,
                          max_workers: int | None = None) -> Image.Image:
    w, h = day_img.size
    # `mask` lets a caller that already needs this exact (w, h, sub_lat,
    # sub_lon, twilight_width_deg) mask for something else (the cloud
    # night-darken layer, in _render_map_image) pass it in instead of
    # this function silently recomputing an identical one - at a large
    # zoomed-in composite this mask is expensive (O(h*w), see
    # _day_night_mask), so paying for it twice was pure waste.
    if mask is None:
        mask = _day_night_mask(w, h, sub_lat, sub_lon, twilight_width_deg, max_workers)
    mask = mask[:, :, None]

    day_arr = np.asarray(day_img, dtype=np.float32)
    night_arr = np.asarray(night_img, dtype=np.float32)

    moon_mask = None
    if moon_glow_intensity > 0 and moon_illum > 0 and moon_lat is not None:
        # Computed once up front (not per row band below) - same great-
        # circle zenith math as the sun's day/night mask, just fainter,
        # cooler-toned, and confined to the already-dark side via (1 -
        # mask). _day_night_mask is itself row-band-parallel already.
        moon_mask = _day_night_mask(w, h, moon_lat, moon_lon, 12.0, max_workers)[:, :, None]

    dim_factor = max(0.0, 0.12 * (1.0 - night_darkness))
    tint = np.array([255.0, 140.0, 70.0], dtype=np.float32)
    moon_tint = np.array([190.0, 205.0, 230.0], dtype=np.float32)

    # Everything below is purely per-pixel (no row depends on any other
    # row), so it's run as independent row bands via _parallel_apply
    # instead of on the whole image at once - a real, exact (not
    # approximate) multi-core win on the large arrays a zoomed-in
    # composite produces. See _parallel_apply's docstring.
    def process_band(lo: int, hi: int) -> np.ndarray:
        day = day_arr[lo:hi]
        night = night_arr[lo:hi]
        m = mask[lo:hi]
        if night_light_brightness != 1.0:
            # City-lights intensity slider: scales the whole night map
            # before the darkness weighting below, so brighter lights
            # stay bright and the ocean floor stays governed by
            # night_darkness.
            night = night * night_light_brightness

        # Night side rendering:
        # - Bright city lights (from the Black Marble night map) should
        #   stay vivid so they're the visual focus of the dark side.
        # - Unlit land/ocean should look genuinely dark. The catch is
        #   that the Black Marble source itself has heavily blue-tinted
        #   oceans (mean B channel ~44 vs R ~7), so simply blending it
        #   against the day map ends up looking "just tinted blue at
        #   night" - the user's actual complaint - even though we're
        #   using the correct night map.
        # - `night_darkness` (0..1) both suppresses the day-map fallback
        #   AND scales down the dim parts of the night map itself, while
        #   preserving bright pixels (city lights) untouched. This gives
        #   the user a slider that goes from the old washed-out look to
        #   a proper deep-black night with just lights showing.
        dim_day = day * dim_factor

        # Nonlinear night-map darkening: preserve bright pixels (max
        # channel value close to 255) so city lights don't dim;
        # aggressively darken mid-tones (the blue oceans) proportional
        # to the slider. This is a per-pixel brightness weight in
        # [0, 1] where 1 = "as bright as it gets, don't touch" and lower
        # values scale the whole pixel down.
        #
        # ndarray.max(axis=2, ...) goes through numpy's generic
        # reduction machinery; for a small fixed axis (3 channels)
        # chaining np.maximum over the three channel slices does the
        # same reduction ~7x faster in practice since it's a plain
        # elementwise ufunc instead of an axis-reduce loop.
        max_chan = np.maximum(np.maximum(night[..., 0], night[..., 1]),
                              night[..., 2])[..., None] / 255.0
        # brightness_weight rises fast toward 1 as pixels get bright, so
        # city-light pixels (max_chan ~1) keep almost their full value
        # while dim pixels (max_chan < 0.4, i.e. most ocean) get scaled
        # way down.
        brightness_weight = max_chan ** 0.6
        dark_scale = 1.0 - night_darkness * (1.0 - brightness_weight)
        darkened_night = night * dark_scale

        night_layer = np.maximum(darkened_night, dim_day)

        # Lerp form (night_layer + m*(day - night_layer)) instead of
        # day*m + night_layer*(1-m): same result, one fewer full-size
        # multiply and reusable via in-place ops on the (already-
        # disposable) difference array - about 2x faster at this array
        # size.
        out = np.subtract(day, night_layer)
        out *= m
        out += night_layer

        if twilight_glow:
            # A warm atmospheric tint concentrated on the terminator
            # itself: m*(1-m) peaks at the day/night midpoint and is
            # zero in full day and full night, so the glow hugs the
            # twilight band.
            glow_band = m * (1.0 - m) * 4.0
            diff = np.subtract(tint, out)
            diff *= glow_band
            diff *= 0.35
            out = out + diff

        if moon_mask is not None:
            # Squaring the "how dark is it here" term keeps the glow
            # mostly out of the dusk/dawn twilight band, where it would
            # otherwise muddy the terminator's own colors - moonlight
            # only really reads once the sky is properly dark.
            night_depth = (1 - m) ** 2
            moon_light = (moon_mask[lo:hi] * moon_illum
                         * moon_glow_intensity) * night_depth
            out = out + moon_light * 55.0 * (moon_tint / 255.0)

        return out

    out = _parallel_apply(h, process_band, max_workers)
    return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8), mode="RGB")


def _composite_real_view(day_img: Image.Image, night_img: Image.Image,
                         sub_lat: float, sub_lon: float,
                         night_view: bool = True,
                         night_light_brightness: float = 1.0,
                         max_workers: int | None = None,
                         lat=None, lon=None) -> Image.Image:
    """Real view's day and night pictures (realview.py) as they look with
    the sun where it is now: light, not pixel values, times the height of
    the sun. No twilight width or darkness to choose. `lat`, `lon`: of the
    rows and columns, in degrees, if it isn't the whole world."""
    from . import realview
    w, h = day_img.size
    day_arr, night_arr = np.asarray(day_img), np.asarray(night_img)
    level = (np.arange(256) / 255.0) ** realview.GAMMA
    day_light = (level * realview.DAY_RANGE).astype(np.float32)
    night_light = (level * night_light_brightness).astype(np.float32)
    to_pixel = ((np.arange(65536) / 65535.0) ** (1 / realview.GAMMA)
                * 255 + 0.5).astype(np.uint8)
    if lat is None:
        lat = 90.0 - (np.arange(h) + 0.5) * 180.0 / h
        lon = -180.0 + (np.arange(w) + 0.5) * 360.0 / w
    lat, lon = np.radians(lat), np.radians(lon)
    s_lat, s_lon = math.radians(sub_lat), math.radians(sub_lon)
    cos_dlon = np.cos(lon - s_lon)[None]

    def band(lo: int, hi: int) -> np.ndarray:
        light = day_light[day_arr[lo:hi]]
        if night_view:
            height = (np.sin(lat[lo:hi])[:, None] * math.sin(s_lat)
                      + np.cos(lat[lo:hi])[:, None] * math.cos(s_lat) * cos_dlon
                      ).astype(np.float32)
            # At sunset there is still about 1/150 of full daylight, gone
            # some 8 degrees below the horizon.
            sun = 0.5 * (height + np.sqrt(height * height + 0.012 ** 2))
            t = np.clip((height + 0.14) / 0.14, 0.0, 1.0)
            light *= (sun * t * t * (3 - 2 * t))[..., None]
            t = np.clip(height / 0.08, 0.0, 1.0)
            light += (night_light[night_arr[lo:hi]]
                      * (1 - t * t * (3 - 2 * t))[..., None])
        return to_pixel[(np.clip(light, 0.0, 1.0) * 65535).astype(np.uint16)]

    return Image.fromarray(_parallel_apply(h, band, max_workers), mode="RGB")


def _real_view_part(box, sharp: tuple[float, float], center_lon: float,
                    sub_lat: float, sub_lon: float, night_view: bool,
                    night_light_brightness: float,
                    max_workers: int | None = None):
    """Real view's finer picture of the area on the screen (realview.py,
    "close-up"), lit for now, as projections._lay_on wants it; or None.
    `box`: what is on the screen, `sharp`: canvas pixels per degree (across,
    down) there."""
    from . import realview
    west, south, east, north = box
    if max(sharp) < 1.1 * realview.W / 360:
        return None  # the world picture is fine enough
    found = realview.close_up(west + center_lon, south, east + center_lon, north)
    if found is None:
        return None
    day, grid = found
    # Not much finer than the canvas, or it would sparkle.
    size = tuple(min(n, round(n * 1.15 * s / grid.per_degree))
                 for n, s in zip(day.size, sharp))
    if size != day.size:
        day = day.resize(size, Image.LANCZOS)
    w, h = size
    per_x, per_y = w * grid.per_degree / grid.w, h * grid.per_degree / grid.h
    lon = grid.west + (np.arange(w) + 0.5) / per_x
    lat = grid.north - (np.arange(h) + 0.5) / per_y
    k = realview.W / 360
    left, top = (grid.west + 180) * k, (90 - grid.north) * k
    with Image.open(realview.NIGHT_PATH) as night:
        night = night.convert("RGB").resize(size, Image.BICUBIC, box=(
            left, top, min(realview.W, left + grid.w / grid.per_degree * k),
            top + grid.h / grid.per_degree * k))
    lit = _composite_real_view(day, night, sub_lat, sub_lon, night_view,
                               night_light_brightness, max_workers, lat, lon)
    lit = _parallel_filter(
        lit, ImageFilter.UnsharpMask(radius=1.5, percent=60, threshold=2),
        pad=12, max_workers=max_workers)
    return (np.asarray(lit), ((grid.west - center_lon + 180) % 360) - 180,
            grid.north, per_x, per_y, realview.RIM)


def _apply_clouds(base: Image.Image, cloud_layer: Image.Image, center_lon: float,
                   opacity: float, density: float = 1.0,
                   night_mask: np.ndarray | None = None,
                   night_darken: float = 0.0,
                   max_workers: int | None = None) -> Image.Image:
    """Overlay the live cloud alpha map.

    opacity (0..1): overall transparency of ALL cloud - a uniform fade.
    density (0..1): overall cloud COVERAGE - thins the cloud field itself.
        Implemented as an alpha threshold-and-restretch: wispy/thin cloud
        (low alpha) disappears first while dense storm cores survive, so
        at 50% density you still see distinct, solid-looking clouds - just
        fewer of them - rather than a uniformly ghostly haze (which is
        what lowering opacity alone gives you). Less physically real, far
        nicer than the whole desktop being blanked out under overcast.
    """
    cloud_layer = _parallel_resize(cloud_layer, base.size, Image.LANCZOS, max_workers)
    cloud_layer = _roll_longitude(cloud_layer, center_lon)

    r, g, b, a = cloud_layer.split()
    density = max(0.0, min(1.0, density))
    if density < 1.0:
        # Threshold rises as density falls; alpha below it is culled and
        # the remainder is re-stretched back to full range so surviving
        # cloud keeps its solid look instead of also going translucent.
        t = int(255 * (1.0 - density))
        if t >= 255:
            a = a.point(lambda p: 0)
        else:
            a = a.point(lambda p, t=t: 0 if p <= t else int((p - t) * 255 / (255 - t)))
    a = a.point(lambda p: int(p * opacity))

    if night_mask is not None and night_darken > 0:
        # Dim the cloud RGB (not just alpha) on the night side, so clouds
        # read as shadowed rather than as a bright patch floating over a
        # dark map. `night_mask` is 1.0 in full day, 0.0 in full night.
        brightness = 1.0 - night_darken * (1.0 - night_mask)
        rgb = np.asarray(Image.merge("RGB", (r, g, b)), dtype=np.float32)
        rgb = rgb * brightness[:, :, None]
        r, g, b = Image.fromarray(np.clip(rgb, 0, 255).astype(np.uint8), "RGB").split()

    cloud_layer = Image.merge("RGBA", (r, g, b, a))

    base = base.convert("RGBA")
    return Image.alpha_composite(base, cloud_layer).convert("RGB")


def _draw_hazards(img: Image.Image, xy_fn,
                  earthquakes: list | None, hurricanes: list | None,
                  style: dict | None = None,
                  text_scale: float = 1.0) -> Image.Image:
    """Draw earthquake and tropical-cyclone overlays on the map.

    `xy_fn(lon, lat)` maps coordinates to canvas pixels, returning None
    for points not visible in the current projection (e.g. the far side
    of the globe view); such markers are simply skipped.

    `style` is an optional dict of display preferences (see the defaults
    in DEFAULT_HAZARD_STYLE). It controls marker shape, colour mode,
    size, and - for earthquakes - whether to print the magnitude number
    beside each marker and how to style that number.

    Both overlays are optional; passing None or an empty list draws
    nothing for that layer. Everything is wrapped so a malformed record
    can never break the render."""
    if not earthquakes and not hurricanes:
        return img

    st = dict(DEFAULT_HAZARD_STYLE)
    if style:
        st.update(style)

    w, h = img.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # ---- Earthquakes (weakest first so strongest end up on top) ----
    eq_size_mult = float(st.get("eq_size", 1.0))
    eq_shape = st.get("eq_shape", "circle")
    eq_color_mode = st.get("eq_color_mode", "magnitude")
    eq_custom = _hex_rgba(st.get("eq_color", "#FF3B30"), 190)
    eq_show_mag = bool(st.get("eq_show_magnitude", False))
    eq_mag_color = _hex_rgba(st.get("eq_mag_color", "#FFFFFF"), 255)
    eq_mag_size = float(st.get("eq_mag_text_size", 1.0))

    for q in reversed(earthquakes or []):
        try:
            mag = q.get("mag", 0.0)
            pos = xy_fn(q["lon"], q["lat"])
            if pos is None:
                continue
            x, y = pos
            base = max(2.0, w / 900.0)
            r = int(base * (1.4 ** max(0.0, mag)) * eq_size_mult)
            r = max(2, min(r, int(w / 12)))
            color = eq_custom if eq_color_mode == "custom" else _quake_color(mag)
            _draw_marker(draw, eq_shape, x, y, r, color,
                         outline=(20, 20, 20, 200))
            if eq_show_mag:
                _draw_hazard_label(
                    draw, f"{mag:.1f}", x + r + max(2, r // 3), y - r,
                    fill=eq_mag_color,
                    size=max(10, int((w / 150) * eq_mag_size * text_scale)))
        except Exception:
            continue

    # ---- Hurricanes ----
    hur_size_mult = float(st.get("hur_size", 1.0))
    hur_shape = st.get("hur_shape", "spiral")
    hur_color_mode = st.get("hur_color_mode", "category")
    hur_custom = _hex_rgba(st.get("hur_color", "#E91EA0"), 245)
    hur_show_name = bool(st.get("hur_show_name", True))
    hur_show_track = bool(st.get("hur_show_track", True))
    hur_show_cone = bool(st.get("hur_show_cone", False))
    hur_show_models = bool(st.get("hur_show_models", False))
    hur_model_ids = st.get("hur_model_ids") or hazards_module.DEFAULT_MODEL_IDS
    hur_show_model_labels = bool(st.get("hur_show_model_labels", True))

    for s in (hurricanes or []):
        if hur_show_cone:
            try:
                _draw_forecast_cone(draw, s.get("_cone_rings"), xy_fn, w)
            except Exception:
                pass
        try:
            _draw_one_storm(draw, overlay, s, w, h, xy_fn,
                            size_mult=hur_size_mult, shape=hur_shape,
                            color_mode=hur_color_mode, custom_color=hur_custom,
                            show_name=hur_show_name, show_track=hur_show_track,
                            text_scale=text_scale)
        except Exception:
            continue
        if hur_show_models:
            try:
                _draw_model_tracks(draw, s, xy_fn, w, hur_model_ids, text_scale,
                                   show_legend=hur_show_model_labels)
            except Exception:
                pass

    return Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")


# Default display preferences for the hazard overlays. The GUI writes a
# subset of these into settings["hazard_style"]; missing keys fall back
# here so older settings files keep working.
DEFAULT_HAZARD_STYLE = {
    # Earthquakes
    "eq_shape": "circle",         # circle | ring | dot | cross
    "eq_color_mode": "magnitude", # magnitude (ramp) | custom
    "eq_color": "#FF3B30",        # used when eq_color_mode == custom
    "eq_size": 1.0,               # marker size multiplier
    "eq_show_magnitude": False,   # print the magnitude number by each quake
    "eq_mag_color": "#FFFFFF",
    "eq_mag_text_size": 1.0,
    # Hurricanes
    "hur_shape": "spiral",        # spiral | ring | dot
    "hur_color_mode": "category", # category (ramp) | custom
    "hur_color": "#E91EA0",
    "hur_size": 1.0,
    "hur_show_name": True,
    "hur_show_track": True,
    "hur_show_cone": False,     # forecast uncertainty cone (opt-in, visually heavy)
    "hur_show_models": False,   # individual model tracks ("noodles"/spaghetti)
    "hur_model_ids": list(hazards_module.DEFAULT_MODEL_IDS),
}


def _hex_rgba(hex_color: str, alpha: int) -> tuple:
    """Convert '#RRGGBB' to an (r, g, b, alpha) tuple; safe on bad input."""
    try:
        c = ImageColor.getrgb(hex_color)
        return (c[0], c[1], c[2], alpha)
    except Exception:
        return (255, 59, 48, alpha)


def _draw_marker(draw: "ImageDraw.ImageDraw", shape: str, x: int, y: int,
                 r: int, color: tuple, outline: tuple) -> None:
    """Draw one hazard marker in the requested shape."""
    if shape == "dot":
        rr = max(2, r // 2)
        draw.ellipse([x - rr, y - rr, x + rr, y + rr], fill=color)
    elif shape == "ring":
        draw.ellipse([x - r, y - r, x + r, y + r], outline=color,
                     width=max(2, r // 3))
    elif shape == "cross":
        wdt = max(2, r // 3)
        draw.line([x - r, y, x + r, y], fill=color, width=wdt)
        draw.line([x, y - r, x, y + r], fill=color, width=wdt)
    else:  # circle (default)
        draw.ellipse([x - r, y - r, x + r, y + r], fill=color,
                     outline=outline, width=1)


def _draw_hazard_label(draw: "ImageDraw.ImageDraw", text: str, x: int, y: int,
                       fill: tuple, size: int) -> None:
    """Draw a small label with a dark outline for readability over any
    terrain (used for the earthquake magnitude number and storm names)."""
    try:
        font = _load_font(size)
    except Exception:
        return
    for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        draw.text((x + dx, y + dy), text, font=font, fill=(0, 0, 0, 210))
    draw.text((x, y), text, font=font, fill=fill)


def _quake_color(mag: float) -> tuple:
    """Yellow (small) -> orange -> red -> magenta (great), semi-transparent."""
    if mag < 3:
        return (255, 235, 59, 150)     # yellow
    if mag < 5:
        return (255, 152, 0, 170)      # orange
    if mag < 6.5:
        return (244, 67, 54, 185)      # red
    if mag < 8:
        return (211, 47, 47, 200)      # deep red
    return (233, 30, 99, 210)          # magenta for the great ones


# Category colour ramp for cyclones (TD..C5).
_CYCLONE_COLORS = {
    0: (120, 180, 255, 230),   # TD - pale blue
    1: (0, 200, 200, 235),     # TS - teal
    2: (0, 230, 120, 235),     # C1 - green
    3: (240, 230, 60, 240),    # C2 - yellow
    4: (255, 160, 30, 240),    # C3 - orange
    5: (255, 70, 70, 245),     # C4 - red
    6: (233, 30, 160, 250),    # C5 - magenta
}


def _draw_wrapped_polyline(draw: "ImageDraw.ImageDraw", lonlat_points: list,
                           xy_fn, canvas_w: int, fill: tuple, width: int) -> None:
    """Draw a polyline of (lon, lat) points through xy_fn, breaking
    wherever a point is invisible in the current projection (the far
    side of a globe) or wherever the projected x jumps by more than half
    the canvas width (the antimeridian wrap) - without this, either case
    would otherwise draw a long false streak across the whole map."""
    pts = [xy_fn(lon, lat) for lon, lat in lonlat_points]
    seg = [p for p in pts[:1] if p is not None]
    for prev, cur in zip(pts, pts[1:]):
        if cur is None or prev is None or abs(cur[0] - prev[0]) > canvas_w / 2:
            if len(seg) >= 2:
                draw.line(seg, fill=fill, width=width)
            seg = [] if cur is None else [cur]
        else:
            seg.append(cur)
    if len(seg) >= 2:
        draw.line(seg, fill=fill, width=width)


def _draw_forecast_cone(draw: "ImageDraw.ImageDraw", rings: list | None,
                        xy_fn, canvas_w: int) -> None:
    """Fill + outline the NHC forecast-uncertainty-cone polygon ring(s).
    A ring is skipped entirely (rather than drawn corrupted) if too many
    of its points fail to project (mostly off-canvas / far side of a
    globe view) or if it appears to cross the antimeridian - splitting a
    filled polygon cleanly across the dateline is real geometry work
    that isn't worth it for how rarely an NHC cone (Atlantic/E-Pacific/
    C-Pacific only) actually approaches 180°."""
    for ring in rings or []:
        if len(ring) < 3:
            continue
        pts = [xy_fn(lon, lat) for lon, lat in ring]
        valid = [p for p in pts if p is not None]
        if len(valid) < 3 or len(valid) < 0.9 * len(pts):
            continue
        wraps = any(a is not None and b is not None
                    and abs(b[0] - a[0]) > canvas_w / 2
                    for a, b in zip(pts, pts[1:]))
        if wraps:
            continue
        draw.polygon(valid, fill=(235, 235, 235, 65))
        draw.line(valid + [valid[0]], fill=(235, 235, 235, 190),
                  width=max(1, canvas_w // 700))


def _draw_model_tracks(draw: "ImageDraw.ImageDraw", storm: dict, xy_fn,
                       canvas_w: int, model_ids: list, text_scale: float = 1.0,
                       show_legend: bool = True) -> None:
    """Draw each requested model's raw forecast track ("noodles"/
    spaghetti) in a fixed per-model colour, plus (unless `show_legend` is
    False) a small legend near the storm so the colours are identifiable
    without opening settings."""
    tracks = storm.get("_model_tracks") or {}
    if not tracks:
        return
    drawn = []
    for model_id in model_ids:
        pts = tracks.get(model_id)
        if not pts or len(pts) < 2:
            continue
        color = hazards_module.MODEL_COLORS.get(model_id, (200, 200, 200))
        _draw_wrapped_polyline(draw, pts, xy_fn, canvas_w, fill=(*color, 205),
                               width=max(1, canvas_w // 1600))
        drawn.append((model_id, color))
    if not drawn or not show_legend:
        return

    center = xy_fn(storm["lon"], storm["lat"])
    if center is None:
        return
    cx, cy = center
    font_size = max(9, int(canvas_w / 190 * text_scale))
    font = _load_font(font_size)
    swatch_w = max(10, font_size)
    line_h = font_size + 3
    pad = 4
    # Below-left of the glyph by default - the name/category label from
    # _draw_one_storm sits to the upper-right, so this rarely collides.
    box_w = int(max((draw.textlength(m, font=font) for m, _ in drawn),
                    default=40) + swatch_w + pad * 3)
    box_h = line_h * len(drawn) + pad * 2
    lx = cx - swatch_w - box_w // 2
    ly = cy + max(10, canvas_w // 100)
    draw.rounded_rectangle([lx, ly, lx + box_w, ly + box_h], radius=4,
                           fill=(10, 10, 15, 150))
    for i, (model_id, color) in enumerate(drawn):
        yy = ly + pad + i * line_h
        draw.line([lx + pad, yy + font_size // 2,
                   lx + pad + swatch_w, yy + font_size // 2],
                  fill=(*color, 255), width=3)
        draw.text((lx + pad + swatch_w + pad, yy), model_id,
                  font=font, fill=(230, 230, 230, 255))


def _spiral_arm_points(tcx: float, tcy: float, tr: float, eye_r: float,
                       arm_offset_deg: float, arm_span_deg: float, steps: int) -> list:
    pts = []
    for i in range(steps + 1):
        t = i / steps
        angle = math.radians(arm_offset_deg + t * arm_span_deg)
        radius = tr - t * (tr - eye_r * 1.2)
        pts.append((tcx + radius * math.cos(angle), tcy + radius * math.sin(angle)))
    return pts


def _draw_tapered_arm(draw: "ImageDraw.ImageDraw", pts: list, fill: tuple,
                      width_outer: float, steps: int) -> None:
    # PIL has no built-in variable-width polyline, so the taper is faked
    # with progressively thinner segments toward the eye.
    for i in range(steps):
        frac = 1.0 - i / steps
        width = max(1, round(width_outer * (0.4 + 0.6 * frac)))
        draw.line([pts[i], pts[i + 1]], fill=fill, width=width, joint="curve")


def _draw_storm_spiral(img: Image.Image, cx: int, cy: int,
                       r: int, color: tuple) -> None:
    """The classic tropical-cyclone glyph: two arms spiraling inward to a
    central eye, tapering from thick at the outer end to thin near the
    eye. (The original "spiral" shape drew two 180-degree arcs sharing
    one radius, which just traces a plain circle - no actual spiral -
    hence this replacement.)

    Rendered supersampled then LANCZOS-downscaled (the same technique
    the moon-phase icon uses) so the curves stay smooth rather than
    jagged at the small sizes this glyph is usually drawn at, with a
    dark outline behind each arm so it reads against any background
    colour instead of blending into a similarly-toned patch of ocean or
    cloud."""
    ss = 4  # supersampling factor
    d = max(2, r * 2)
    tile = Image.new("RGBA", (d * ss, d * ss), (0, 0, 0, 0))
    tdraw = ImageDraw.Draw(tile)
    tcx = tcy = d * ss / 2.0
    tr = r * ss

    eye_r = max(2 * ss, tr * 0.30)
    arm_span_deg = 260
    steps = 28
    arm_width = max(2 * ss, tr / 4)
    outline_width = arm_width + 2 * ss

    for arm_offset in (0, 180):
        pts = _spiral_arm_points(tcx, tcy, tr, eye_r, arm_offset, arm_span_deg, steps)
        _draw_tapered_arm(tdraw, pts, (15, 15, 20, 215), outline_width, steps)
    for arm_offset in (0, 180):
        pts = _spiral_arm_points(tcx, tcy, tr, eye_r, arm_offset, arm_span_deg, steps)
        _draw_tapered_arm(tdraw, pts, color, arm_width, steps)

    eye_r = int(eye_r)
    tdraw.ellipse([tcx - eye_r, tcy - eye_r, tcx + eye_r, tcy + eye_r],
                 fill=color, outline=(255, 255, 255, 235), width=2 * ss)

    tile = tile.resize((d, d), Image.LANCZOS)
    img.paste(tile, (cx - d // 2, cy - d // 2), tile)


def _draw_one_storm(draw: ImageDraw.ImageDraw, img: Image.Image, storm: dict,
                    w: int, h: int, xy_fn, size_mult: float = 1.0,
                    shape: str = "spiral", color_mode: str = "category",
                    custom_color: tuple = (233, 30, 160, 250),
                    show_name: bool = True, show_track: bool = True,
                    text_scale: float = 1.0) -> None:
    rank = storm.get("cat_rank", 0)
    color = (custom_color if color_mode == "custom"
             else _CYCLONE_COLORS.get(rank, (200, 200, 200, 235)))

    # Track polyline first, so the glyph sits on top of it.
    track = storm.get("_track_points") or []
    if show_track and len(track) >= 2:
        _draw_wrapped_polyline(draw, track, xy_fn, w,
                               fill=(255, 255, 255, 150), width=max(1, w // 1400))

    center = xy_fn(storm["lon"], storm["lat"])
    if center is None:
        return
    cx, cy = center
    # int() must wrap the WHOLE expression (size_mult included) - PIL's
    # draw.ellipse/arc reject a float `width=` argument outright, and
    # int(...) * size_mult (size_mult a float, e.g. the default 1.0)
    # produces a float again even though the inner term was cast. That
    # gap is exactly why "ring"/"spiral" (which pass width=) silently
    # failed to draw while "dot" (fill= only, no width=) still worked.
    r = max(6, int(((w / 130) + rank * max(2, w // 900)) * size_mult))

    if shape == "dot":
        rr = max(3, r // 2)
        draw.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], fill=color)
    elif shape == "ring":
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=color,
                     width=max(2, r // 4))
    else:  # spiral (default)
        _draw_storm_spiral(img, cx, cy, r, color)

    # Name + category label beside the glyph.
    if show_name:
        label = f"{storm.get('name', '')} ({storm.get('category', '?')})".strip()
        if label:
            _draw_hazard_label(draw, label, cx + r + 4, cy - r,
                               fill=(255, 255, 255, 240),
                               size=max(11, int(w / 130 * text_scale)))


def _lonlat_to_xy(lon: float, lat: float, width: int, height: int, center_lon: float) -> tuple[int, int]:
    rel_lon = ((lon - center_lon + 180) % 360) - 180
    x = (rel_lon + 180) / 360 * width
    y = (90 - lat) / 180 * height
    return int(x), int(y)


def _load_font(size: int) -> ImageFont.FreeTypeFont:
    """Legacy default-font loader kept for backwards compatibility; prefer
    fonts.resolve(family, style, size) for per-field font choices."""
    from . import fonts as fonts_module
    return fonts_module.resolve(fonts_module.DEFAULT_FAMILY, "Bold", size)


def _field_style(city: dict, field: str, base_font_size: int,
                  default_color: tuple) -> dict:
    """Resolve per-field label styling. Each field (name/time/weather/notes)
    can have its own font family, style, size multiplier, and colour.
    Legacy configs without any per-field style keys fall back to the
    label_scale + text_color values used before this feature."""
    prefix = f"{field}_"
    from . import fonts as fonts_module

    family = city.get(f"{prefix}font_family",
                       city.get("font_family", fonts_module.DEFAULT_FAMILY))
    style = city.get(f"{prefix}font_style",
                       city.get("font_style", "Bold"))
    scale_default = float(city.get("label_scale", 1.0))
    scale = float(city.get(f"{prefix}font_scale", scale_default))
    color = city.get(f"{prefix}color", city.get("text_color", list(default_color)))

    size = max(8, int(base_font_size * scale))
    font = fonts_module.resolve(family, style, size)

    return {
        "font": font,
        "font_size": size,
        "color": tuple(color),
    }


# Default label layout: each row is a list of fields that render side by
# side. Fields not turned on (show_*=False) are dropped; empty rows are
# skipped. If a city has no `label_layout` set, this is used.
DEFAULT_LABEL_LAYOUT = [
    ["name", "time"],
    ["weather"],
    ["notes"],
]


def _weather_text(weather_reading, temp_units: str, city: dict) -> str:
    """Build the weather line text, honoring per-city overrides.

    Supported weather-format overrides in the city dict:
      weather_show_emoji : bool (default True) - include the ☀/🌧/etc glyph
      weather_show_temp  : bool (default True) - include "24°C"
      weather_show_label : bool (default True) - include "Clear"/"Rain"
      weather_label_map  : dict {condition -> replacement} - lets the user
                          say "Sunny" instead of "Clear", "Wet" instead of
                          "Rain", etc. Case-insensitive lookup on the API's
                          label ("Clear", "Overcast", "Light rain", ...).
      weather_custom_format : str - overrides everything else; a Python
                          format string with placeholders {emoji}, {temp},
                          {label}, {code}. If set, that string is rendered
                          verbatim (with placeholders substituted).
    """
    if weather_reading is None:
        return ""

    label = weather_reading.label or ""
    label_map = city.get("weather_label_map") or {}
    if isinstance(label_map, dict) and label:
        # Case-insensitive key match; user might type "clear" or "Clear".
        for src, dst in label_map.items():
            if src.strip().lower() == label.strip().lower():
                label = dst
                break

    custom = city.get("weather_custom_format")
    if custom:
        try:
            return custom.format(
                emoji=weather_reading.emoji,
                temp=weather_reading.temp_display(temp_units),
                label=label,
                code=weather_reading.code,
            )
        except (KeyError, IndexError):
            pass  # Bad format string - fall through to the default composition.

    parts = []
    if city.get("weather_show_emoji", True) and weather_reading.emoji:
        parts.append(weather_reading.emoji)
    if city.get("weather_show_temp", True):
        parts.append(weather_reading.temp_display(temp_units))
    if city.get("weather_show_label", True) and label and label != "--":
        parts.append(label)
    return "  ".join(parts)


def _make_field_segment(field: str, city: dict, now_utc: datetime,
                         weather_reading, temp_units: str,
                         base_font_size: int, default_color: tuple) -> dict | None:
    """Build one styled segment for a given field (name/time/weather/notes),
    or return None if that field is disabled or has no content."""
    if field == "name":
        if not city.get("show_name", True):
            return None
        seg = _field_style(city, "name", base_font_size, default_color)
        seg["text"] = city.get("name", "Unnamed")
        return seg
    if field == "time":
        if not city.get("show_time", True):
            return None
        try:
            text = now_utc.astimezone(ZoneInfo(city["tz"])).strftime("%H:%M")
        except Exception:
            text = "--:--"
        seg = _field_style(city, "time", base_font_size, default_color)
        seg["text"] = text
        return seg
    if field == "weather":
        if not city.get("show_weather", False):
            return None
        text = _weather_text(weather_reading, temp_units, city)
        if not text:
            return None
        seg = _field_style(city, "weather", base_font_size, default_color)
        seg["text"] = text
        return seg
    if field == "notes":
        # Notes are special: one field can produce MULTIPLE wrapped lines.
        # Callers handle this via _build_label_rows below.
        return None
    return None


def _build_notes_segments(city: dict, base_font_size: int,
                           default_color: tuple) -> list[dict]:
    if not city.get("show_notes", False):
        return []
    note = (city.get("notes") or "").strip()
    if not note:
        return []
    style = _field_style(city, "notes", base_font_size, default_color)
    words = note.split()
    wrapped: list[str] = []
    current = ""
    for word in words:
        trial = f"{current} {word}".strip()
        if len(trial) > 26 and current:
            wrapped.append(current)
            current = word
        else:
            current = trial
    if current:
        wrapped.append(current)
    result = []
    for line in wrapped[:3]:
        seg = dict(style)
        seg["text"] = line
        result.append(seg)
    return result


def _build_label_rows(city: dict, now_utc: datetime,
                       weather_reading, temp_units: str,
                       base_font_size: int, default_color: tuple) -> list[list[dict]]:
    """Return a list of rows; each row is a list of styled segments that
    render horizontally next to each other. Honors `city["label_layout"]`
    if present, else uses DEFAULT_LABEL_LAYOUT.

    Rows that resolve to no visible segments are dropped; if the whole
    label ends up empty (all fields disabled), we fall back to just the
    name so no city ever renders as a bare marker with no text."""
    layout = city.get("label_layout") or DEFAULT_LABEL_LAYOUT
    rows: list[list[dict]] = []

    for row_fields in layout:
        row: list[dict] = []
        for field in row_fields:
            if field == "notes":
                # Notes rows expand into per-line segments below; the
                # layout row contributes one "notes" bucket that becomes
                # 1..N actual rows.
                for seg in _build_notes_segments(city, base_font_size, default_color):
                    rows.append([seg])
                continue
            seg = _make_field_segment(field, city, now_utc, weather_reading,
                                        temp_units, base_font_size, default_color)
            if seg is not None:
                row.append(seg)
        if row:
            rows.append(row)

    if not rows:
        seg = _field_style(city, "name", base_font_size, default_color)
        seg["text"] = city.get("name", "Unnamed")
        rows.append([seg])
    return rows


def _draw_marker_shape(draw: ImageDraw.ImageDraw, x: int, y: int, r: int,
                        color: tuple, style: str) -> None:
    outline = (20, 20, 20, 255)
    fill = (*color, 255)
    if style == "square":
        draw.rectangle([x - r, y - r, x + r, y + r], fill=fill, outline=outline, width=2)
    elif style == "diamond":
        draw.polygon([(x, y - r), (x + r, y), (x, y + r), (x - r, y)],
                     fill=fill, outline=outline)
    elif style == "star":
        import math as _math
        points = []
        for i in range(10):
            angle = -_math.pi / 2 + i * _math.pi / 5
            rr = r if i % 2 == 0 else r / 2.4
            points.append((x + rr * _math.cos(angle), y + rr * _math.sin(angle)))
        draw.polygon(points, fill=fill, outline=outline)
    elif style == "ring":
        draw.ellipse([x - r, y - r, x + r, y + r],
                     fill=None, outline=(*color, 255), width=max(2, r // 2))
    else:  # "dot" (default) - filled circle
        draw.ellipse([x - r, y - r, x + r, y + r], fill=fill, outline=outline, width=2)


def _draw_city_markers(img: Image.Image, cities: list[dict], now_utc: datetime,
                        xy_fn, temp_units: str = "C",
                        weather_by_city: dict | None = None,
                        text_scale: float = 1.0) -> Image.Image:
    """Draw a labeled marker for each city.

    `xy_fn(lon, lat)` maps coordinates to canvas pixels, returning None
    for points not visible in the current projection; those cities are
    skipped entirely (marker and label).

    Per-city fields honored (all optional):
        name, lat, lon, tz, color                    - required basics
        marker_style       - "dot" (default) | "square" | "diamond" | "star" | "ring"
        marker_size        - float multiplier, default 1.0
        label_side         - "right" (default) | "left" | "top" | "bottom" | "auto"
        label_offset_x/_y  - additional pixels to nudge the label
        show_name          - default True
        show_time          - default True
        show_weather       - default False
        show_notes         - default False
        notes              - free text
        text_color         - [R, G, B] override, default white
        background_alpha   - 0-255, default 165 (0 = fully transparent label bg)
        label_scale        - float multiplier for label font size, default 1.0
    """
    weather_by_city = weather_by_city or {}
    draw = ImageDraw.Draw(img, "RGBA")
    w, h = img.size
    # Marker dots keep the unscaled size; only label text follows the
    # global text-size setting (on top of any per-city label_scale).
    marker_base_size = max(11, w // 220)
    base_font_size = max(8, int(round(marker_base_size * text_scale)))
    placed_boxes: list[tuple[int, int, int, int]] = []

    def _overlaps(box: tuple[int, int, int, int]) -> bool:
        for other in placed_boxes:
            if not (box[2] < other[0] or box[0] > other[2]
                    or box[3] < other[1] or box[1] > other[3]):
                return True
        return False

    for i, city in enumerate(cities):
        lon, lat = city["lon"], city["lat"]
        pos = xy_fn(lon, lat)
        if pos is None:
            continue
        x, y = pos

        color = tuple(city.get("color", (255, 210, 60)))
        marker_style = city.get("marker_style", "dot")
        size_mult = float(city.get("marker_size", 1.0))
        marker_r = max(3, int((marker_base_size // 3) * size_mult))
        _draw_marker_shape(draw, x, y, marker_r, color, marker_style)

        weather_reading = weather_by_city.get(i)
        default_text_color = tuple(city.get("text_color", (255, 255, 255)))
        rows = _build_label_rows(
            city, now_utc, weather_reading, temp_units,
            base_font_size, default_text_color,
        )

        # For each row, measure its total width (sum of segment widths +
        # gaps between them) and its height (max of segment heights).
        inter_field_gap = 12  # px between multiple fields on the same row
        line_spacing = 3

        row_metrics: list[dict] = []  # per-row {segments: [{seg, bbox}], w, h}
        for row in rows:
            seg_infos = []
            for seg in row:
                bbox = draw.textbbox((0, 0), seg["text"], font=seg["font"])
                seg_infos.append({
                    "seg": seg,
                    "bbox": bbox,
                    "w": bbox[2] - bbox[0],
                    "h": bbox[3] - bbox[1],
                    "ybase": bbox[1],
                })
            if not seg_infos:
                continue
            row_w = sum(s["w"] for s in seg_infos) + \
                     inter_field_gap * (len(seg_infos) - 1)
            row_h = max(s["h"] for s in seg_infos)
            row_metrics.append({"segs": seg_infos, "w": row_w, "h": row_h})

        text_w = max((r["w"] for r in row_metrics), default=0)
        text_h = sum(r["h"] for r in row_metrics) + \
                  line_spacing * max(0, len(row_metrics) - 1)

        pad_x, pad_y = 8, 5
        box_w = text_w + pad_x * 2
        box_h = text_h + pad_y * 2

        # Preferred anchor side. "auto" picks whichever side has more
        # horizontal room, matching the original behavior; the explicit
        # values let the user override that per city.
        side = city.get("label_side", "right")
        if side == "auto":
            side = "right" if x + marker_r + 8 + box_w <= w else "left"

        offset_x = int(city.get("label_offset_x", 0))
        offset_y = int(city.get("label_offset_y", 0))

        gap = 8
        if side == "left":
            label_x = x - marker_r - gap - box_w + offset_x
            base_y = y - box_h // 2 + offset_y
        elif side == "top":
            label_x = x - box_w // 2 + offset_x
            base_y = y - marker_r - gap - box_h + offset_y
        elif side == "bottom":
            label_x = x - box_w // 2 + offset_x
            base_y = y + marker_r + gap + offset_y
        else:  # "right"
            label_x = x + marker_r + gap + offset_x
            base_y = y - box_h // 2 + offset_y

        # Nudge vertically in steps if the preferred slot collides with
        # an already-placed label (up/down alternation, up to 6 steps).
        label_y = base_y
        step_h = box_h + 3
        placed = False
        for offset_steps in range(0, 7):
            for direction in (1, -1) if offset_steps else (1,):
                candidate_y = base_y + direction * offset_steps * step_h
                candidate = (label_x, candidate_y,
                             label_x + box_w, candidate_y + box_h)
                if (not _overlaps(candidate)
                        and candidate[0] >= 0 and candidate[2] <= w
                        and candidate[1] >= 0 and candidate[3] <= h):
                    label_y = candidate_y
                    placed = True
                    break
            if placed:
                break

        box = (label_x, label_y, label_x + box_w, label_y + box_h)
        placed_boxes.append(box)

        bg_alpha = int(city.get("background_alpha", 165))
        if bg_alpha > 0:
            draw.rounded_rectangle(list(box), radius=6, fill=(15, 15, 20, bg_alpha))

        # Draw each row: fields left-to-right, rows top-to-bottom.
        y_cursor = label_y + pad_y
        for row in row_metrics:
            x_cursor = label_x + pad_x
            # Vertically center each field within the row's height so a
            # small "24°C" doesn't sit off-baseline against a larger name.
            for s in row["segs"]:
                y_offset = (row["h"] - s["h"]) // 2
                draw.text((x_cursor, y_cursor + y_offset - s["ybase"]),
                           s["seg"]["text"], font=s["seg"]["font"],
                           fill=(*s["seg"]["color"], 255))
                x_cursor += s["w"] + inter_field_gap
            y_cursor += row["h"] + line_spacing

    return img


# ---------------------------------------------------------------------------
# View layer: map projections, solar-system viewpoints, and the sky/space
# decorations that only make sense once the flat map can be warped (star
# backdrop, globe atmosphere, moon-phase icon, sun/moon ground markers).
# The flat equirectangular pipeline above is untouched: when the view is
# the plain flat map every function here is skipped.

# center_mode "view_<body>" -> planets.viewpoint body name.
VIEWPOINT_CENTER_MODES = {f"view_{body}": body for body in planets_module.BODIES}

# Everything the view layer can change, with the defaults giving exactly
# the classic flat wallpaper. Callers pass a partial dict (usually built
# from settings); missing keys fall back here.
DEFAULT_VIEW = {
    "projection": "equirectangular",
    "center_mode": "fixed",   # fixed | subsolar | antisolar | sublunar |
                               # antilunar | rotating | storm | view_<body>
    "lat_mode": "custom",     # custom | equator | object
    "rotation_speed_deg_per_min": 1.0,
    "zoom": 1.0,
    "center_lat": 0.0,        # view latitude (oblique aspect / globe tilt)
    "straight_equator": False,
    "fill_screen": False,
    "fill_poles": True,
    "globe_view_distance_km": 0.0,
    # Globe (and dual-globe) scale: "fit" = the disc exactly fits the
    # screen's smaller side (classic look), "fit_height"/"fit_width" fill
    # that dimension (the other may crop), "actual" = true angular size
    # as seen from globe_view_distance_km through a camera with
    # globe_view_angle_deg field of view - from the Moon Earth is a small
    # disc, from Mars a dot; narrow the view angle (telephoto) to zoom in.
    "globe_scale_mode": "fit",
    "globe_view_angle_deg": 60.0,
    "globe_up": 0.0,          # moved up by this share of the picture's height
    "background": (0, 0, 0),
    "show_stars": False,
    "star_density": 1.0,
    "twilight_glow": False,
    "night_light_brightness": 1.0,
    "night_cloud_darken": 0.0,
    "moon_glow_intensity": 0.0,
    "atmosphere_glow": False,
    "atmosphere_glow_intensity": 1.0,
    "show_moon": False,
    "moon_position": "top_right",
    "show_sun_marker": False,
    "show_moon_marker": False,
    "resize_filter": "lanczos",
    "warp_sampling": "bilinear",
    # Multiplies the text size of city labels, earthquake magnitude
    # numbers, and storm names (markers/glyphs keep their own size).
    "text_scale": 1.0,
    # Real view: lay the finer picture of a zoomed-in area on top, if there
    # is one (realview.py). "wallpaper": this render is for the screen, so
    # the next close-up should be of what it shows.
    "real_view_detail": False,
    "wallpaper": False,
    "one_off": False,         # an image to save: keep nothing for next time
    "supersample": 1.0,       # set by render()
}


def resolve_view_center(view: dict, when: datetime,
                        hurricanes: list | None = None,
                        ) -> tuple[float | None, float | None, float]:
    """Resolve the view dict's center_mode into concrete coordinates.

    Returns (center_lon, follow_lat, view_distance_km_override):
    center_lon is None when the mode is "fixed" (keep the caller's own
    longitude); follow_lat is None when the mode doesn't track an object;
    the distance override is 0 unless a view_<body> mode supplies the
    body's real current distance."""
    mode = view.get("center_mode", "fixed")
    sub_lat, sub_lon = subsolar_point(when)
    if mode == "subsolar":
        return sub_lon, sub_lat, 0.0
    if mode == "antisolar":
        return ((sub_lon + 360) % 360) - 180, -sub_lat, 0.0
    if mode in ("sublunar", "antilunar"):
        moon_lat, moon_lon = sublunar_point(when)
        if mode == "sublunar":
            return moon_lon, moon_lat, 0.0
        return ((moon_lon + 360) % 360) - 180, -moon_lat, 0.0
    if mode == "rotating":
        # Wall-clock-derived so restarts/pauses need no saved rotation
        # state: the view is a pure function of the current time.
        speed = float(view.get("rotation_speed_deg_per_min", 1.0))
        minutes = when.timestamp() / 60.0
        lon = ((minutes * speed) % 360.0 + 180.0) % 360.0 - 180.0
        return lon, None, 0.0
    if mode == "storm":
        # Storm positions may come from the drawn hurricane list, or -
        # when hurricane markers are switched off - from a positions-only
        # list the caller stashed in the view dict.
        storms = hurricanes or view.get("storm_positions")
        if storms:
            strongest = max(storms, key=lambda s: s.get("intensity_kt") or 0)
            return strongest["lon"], strongest["lat"], 0.0
        return None, None, 0.0
    if mode in VIEWPOINT_CENTER_MODES:
        lat, lon, dist_km = planets_module.viewpoint(
            VIEWPOINT_CENTER_MODES[mode], when)
        return lon, lat, dist_km
    return None, None, 0.0


# Star fields are deterministic per (size, density) so the sky doesn't
# shimmer between renders, and cached because the same size is re-rendered
# every tick.
_STAR_CACHE: dict[tuple[int, int, float], np.ndarray] = {}


def _star_field(width: int, height: int, density: float,
                background: tuple[int, int, int]) -> np.ndarray:
    """A full-canvas HxWx3 night-sky backdrop: the letterbox background
    color with a seeded scatter of stars. Seeded from the resolution (not
    time) so repeated renders are pixel-identical."""
    key = (width, height, round(density, 3))
    field = _STAR_CACHE.get(key)
    if field is None:
        rng = np.random.default_rng(
            0xEA27 ^ (width * 73856093) ^ (height * 19349663))
        field = np.zeros((height, width, 3), dtype=np.uint8)
        count = max(1, int(width * height / 2500 * density))
        xs = rng.integers(0, width, count)
        ys = rng.integers(0, height, count)
        # Cubing the uniform draw skews the population dim - mostly faint
        # background stars with a sprinkling of bright ones, like a real sky.
        levels = (rng.random(count) ** 3 * 195 + 35).astype(np.uint8)
        field[ys, xs] = levels[:, None]
        # The brightest few get a small cross of glow so they read as
        # "bright star" rather than a stray hot pixel.
        bright = max(1, count // 40)
        bx, by = xs[:bright], ys[:bright]
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx = np.clip(bx + dx, 0, width - 1)
            ny = np.clip(by + dy, 0, height - 1)
            field[ny, nx] = np.maximum(field[ny, nx], 90)
        field[by, bx] = 255
        _STAR_CACHE[key] = field
    return np.maximum(field, np.array(background, dtype=np.uint8))


def draw_moon_overlay(img: Image.Image, when: datetime, position: str) -> Image.Image:
    """Draw the current moon phase as a small shaded disc in a corner of
    the final canvas. Works in output space, after any projection warp, so
    it renders identically for every projection. Applied once by render()
    on the fully-composed image (never per monitor / per antipode half),
    so 'top right' always means the top right of the whole wallpaper."""
    phase = moon_phase(when)
    w, h = img.size
    size = max(24, h // 12)

    # Render supersampled then LANCZOS down for clean antialiased edges.
    ss = 3
    n = size * ss
    coords = (np.arange(n) + 0.5) / (n / 2) - 1.0  # [-1, 1] across the disc
    x = coords[None, :]
    y = coords[:, None]
    r2 = x * x + y * y
    z = np.sqrt(np.clip(1.0 - r2, 0.0, None))

    # Treat the disc as a sphere lit from the phase angle: 0 = new (sun
    # behind the moon), 0.5 = full. The x*sin - z*cos sign test naturally
    # lights the correct (waxing right / waning left) side.
    angle = 2 * math.pi * phase
    lit = (x * math.sin(angle) - z * math.cos(angle)) > 0

    lit_color = np.array([228, 226, 210], dtype=np.float32)
    dark_color = np.array([38, 40, 48], dtype=np.float32)
    rgb = np.where(lit[..., None], lit_color, dark_color)
    rgb = rgb * (0.85 + 0.15 * z[..., None])  # subtle limb shading
    alpha = np.where(r2 <= 1.0, 255.0, 0.0)

    tile = np.dstack([rgb, alpha[..., None]]).astype(np.uint8)
    moon = Image.fromarray(tile, "RGBA").resize((size, size), Image.LANCZOS)

    margin = max(12, size // 2)
    corners = {
        "top_left": (margin, margin),
        "top_right": (w - size - margin, margin),
        "bottom_left": (margin, h - size - margin),
        "bottom_right": (w - size - margin, h - size - margin),
    }
    img = img.convert("RGBA")
    img.alpha_composite(moon, corners.get(position, corners["top_right"]))
    return img.convert("RGB")


def _draw_globe_atmosphere(img: Image.Image, proj, sub_lat: float, sub_lon: float,
                            cx: float, cy: float, scale: float,
                            intensity: float) -> Image.Image:
    """The atmosphere as it actually looks from space, instead of a fat
    decorative glow ring:

    - a THIN luminous shell hugging the limb (the real atmosphere's
      visible scattering layer is on the order of 1% of Earth's radius),
      brightest right at the surface and falling off exponentially -
      white-blue at its base grading to deep blue at its outer edge;
    - visible only where the limb is sunlit, with a warm orange band
      where the terminator crosses the limb (sunlight grazing through
      the atmosphere at sunrise/sunset);
    - a subtle bluish haze ON the day-side disc near the limb, where the
      viewing path through the air is longest (the grazing-angle haze in
      every photo of Earth);
    - a barely-there teal airglow line on the night limb (the faint
      oxygen emission layer visible in ISS night photos).

    `scale` is the full projection-plane-to-pixels factor (zoom included),
    which for the globe (half_w = 1) is also the limb radius in pixels.
    `sub_lat`/`sub_lon` must already be relative to the map center."""
    if intensity <= 0:
        return img
    w, h = img.size
    radius_px = scale
    # Shell thickness: physically ~1%, drawn slightly thicker so it stays
    # visible at desktop sizes, but never less than a couple of pixels.
    shell_px = max(radius_px * 0.025, 2.5)
    outer = radius_px + shell_px * 3.0  # beyond ~3 falloff lengths it's ~0

    x0 = max(0, int(cx - outer - 2)); x1 = min(w, int(cx + outer + 2))
    y0 = max(0, int(cy - outer - 2)); y1 = min(h, int(cy + outer + 2))
    if x1 <= x0 or y1 <= y0:
        return img

    xs = np.arange(x0, x1) + 0.5
    ys = np.arange(y0, y1) + 0.5
    Xg, Yg = np.meshgrid(xs, ys)
    dxp = (Xg - cx) / scale
    dyp = (cy - Yg) / scale
    r_px = np.sqrt((Xg - cx) ** 2 + (Yg - cy) ** 2)

    # How lit is the nearest point of the limb/surface here? (Outside the
    # disc the orthographic inverse clamps to the limb, which is exactly
    # the illumination the glow above that limb should follow.)
    lon, lat, _ = proj.inverse(dxp, dyp)
    sub_lat_r, sub_lon_r = math.radians(sub_lat), math.radians(sub_lon)
    cos_zenith = (np.sin(lat) * math.sin(sub_lat_r)
                  + np.cos(lat) * math.cos(sub_lat_r) * np.cos(lon - sub_lon_r))
    day = np.clip((cos_zenith + 0.08) / 0.30, 0.0, 1.0)
    day = day * day * (3 - 2 * day)
    # Terminator band: sunlight grazing the limb -> warm sunset colours.
    twilight = np.exp(-(cos_zenith / 0.14) ** 2)

    base_blue = np.array([110.0, 165.0, 255.0], dtype=np.float32)
    limb_white = np.array([225.0, 240.0, 255.0], dtype=np.float32)
    sunset = np.array([255.0, 135.0, 70.0], dtype=np.float32)
    airglow = np.array([70.0, 160.0, 130.0], dtype=np.float32)

    add = np.zeros((*r_px.shape, 3), dtype=np.float32)

    # --- Outer shell: exponential falloff, white-blue base -> deep blue.
    dist = (r_px - radius_px) / shell_px
    outside = dist >= 0.0
    falloff = np.where(outside, np.exp(-np.clip(dist, 0, None) * 1.6), 0.0)
    height_mix = np.clip(dist / 2.2, 0.0, 1.0)[..., None]  # 0=base, 1=top
    shell_color = limb_white * (1 - height_mix) + base_blue * height_mix
    lit = (0.95 * day + 0.65 * twilight)[..., None]
    shell = falloff[..., None] * (shell_color * lit
                                  + airglow * 0.05 * (1 - day)[..., None])
    add += shell

    # --- In-disc limb haze: longest viewing path through the air. Ramps
    # up over the outer ~6% of the disc, day side only, slightly warm at
    # the terminator.
    inner = np.clip((r_px / radius_px - 0.94) / 0.06, 0.0, 1.0)
    inner = np.where(r_px < radius_px, inner ** 2.2, 0.0)
    haze = inner[..., None] * (base_blue * 0.32 * day[..., None]
                               + sunset * 0.22 * twilight[..., None])
    add += haze

    out = np.asarray(img.convert("RGB"), dtype=np.float32)
    out[y0:y1, x0:x1] = np.clip(out[y0:y1, x0:x1] + add * intensity, 0, 255)
    return Image.fromarray(out.astype(np.uint8), mode="RGB")


def _draw_sky_markers(img: Image.Image, xy_fn, sub_lat: float, sub_lon: float,
                       moon_lat: float, moon_lon: float,
                       show_sun: bool, show_moon: bool) -> Image.Image:
    """Small ground markers directly "below" the sun/moon - the point on
    the map where each is currently overhead. Reuses the same xy_fn (and
    therefore the same far-side culling) as city markers."""
    if not show_sun and not show_moon:
        return img
    draw = ImageDraw.Draw(img, "RGBA")
    w = img.size[0]
    r = max(5, w // 260)

    if show_sun:
        pos = xy_fn(sub_lon, sub_lat)
        if pos is not None:
            x, y = pos
            for ray in range(8):
                a = ray * math.pi / 4
                x1, y1 = x + math.cos(a) * r * 1.6, y + math.sin(a) * r * 1.6
                x2, y2 = x + math.cos(a) * r * 2.4, y + math.sin(a) * r * 2.4
                draw.line([x1, y1, x2, y2], fill=(255, 210, 60, 220), width=2)
            draw.ellipse([x - r, y - r, x + r, y + r],
                         fill=(255, 220, 90, 255), outline=(120, 80, 0, 255), width=1)

    if show_moon:
        pos = xy_fn(moon_lon, moon_lat)
        if pos is not None:
            x, y = pos
            draw.ellipse([x - r, y - r, x + r, y + r],
                         fill=(220, 222, 230, 255), outline=(60, 60, 70, 255), width=1)
            # A small crescent bite to read as "moon" rather than a plain dot.
            draw.ellipse([x - r + r * 0.6, y - r, x + r + r * 0.6, y + r],
                         fill=(30, 32, 40, 200))

    return img


def _load_void_fill(color_hex: str, image_path: str | None,
                    size: tuple[int, int]) -> Image.Image:
    """Build the void-fill layer that shows outside the map area.

    Order of precedence: image if a valid path is provided, else a solid
    fill of the hex colour. Any exception loading the image silently
    falls back to the colour - a broken image path should never break
    wallpaper rendering."""
    w, h = size
    if image_path:
        try:
            img = Image.open(image_path).convert("RGB")
            # Cover the void area preserving aspect: scale to fill, crop.
            src_w, src_h = img.size
            src_ratio = src_w / max(1, src_h)
            dst_ratio = w / max(1, h)
            if src_ratio > dst_ratio:
                new_h = h
                new_w = int(round(h * src_ratio))
            else:
                new_w = w
                new_h = int(round(w / src_ratio))
            img = img.resize((new_w, new_h), Image.LANCZOS)
            left = (new_w - w) // 2
            top = (new_h - h) // 2
            return img.crop((left, top, left + w, top + h))
        except Exception:
            pass
    try:
        c = ImageColor.getrgb(color_hex)
    except Exception:
        c = (0, 0, 0)
    return Image.new("RGB", (w, h), c)


def _compose_multi_monitor(map_img: Image.Image, virtual_w: int, virtual_h: int,
                            map_w: int, map_h: int, map_x: int, map_y: int,
                            void_color: str, void_image: str | None,
                            tile_map: bool = False) -> Image.Image:
    """Place a rendered map onto a virtual-desktop-sized canvas.

    `map_img` has already been rendered at (map_w, map_h). This function
    just handles the placement + void fill, so it stays cheap when the
    map exactly fills the desktop (no void areas at all).

    If the map fully covers the virtual desktop we skip the void layer
    entirely - saves memory and one Image allocation per render at the
    common 1.0x zoom / no offset case.

    `tile_map`: when True, repeat the map horizontally to the left and
    right of its placement until the whole canvas width is covered.
    This is exactly what an equirectangular projection expects - the
    right edge of the map is the same longitude as the left edge, so
    the seam is invisible. Vertical tiling isn't meaningful (poles) so
    it isn't offered. Perfect for ultrawide monitors where a natural
    2:1 map leaves horizontal void bars that the user would rather see
    filled with more map."""
    fully_covers = (map_x <= 0 and map_y <= 0
                    and map_x + map_w >= virtual_w
                    and map_y + map_h >= virtual_h)
    if fully_covers and not tile_map:
        # Just crop the map to the desktop rect - no void ever visible.
        crop_left = -map_x
        crop_top = -map_y
        return map_img.crop((crop_left, crop_top,
                             crop_left + virtual_w, crop_top + virtual_h))

    canvas = _load_void_fill(void_color, void_image, (virtual_w, virtual_h))
    canvas.paste(map_img, (map_x, map_y))
    if tile_map and map_w > 0:
        # Tile to the left: each copy `map_w` further left than the last,
        # stop once no part of the copy would land on the canvas.
        x = map_x - map_w
        while x + map_w > 0:
            canvas.paste(map_img, (x, map_y))
            x -= map_w
        # Tile to the right, same idea.
        x = map_x + map_w
        while x < virtual_w:
            canvas.paste(map_img, (x, map_y))
            x += map_w
    return canvas


def _render_map_image(width: int, height: int, cities: list[dict],
                       when: datetime, sub_lat: float, sub_lon: float,
                       map_id: str, center_lon: float,
                       twilight_width_deg: float, night_darkness: float,
                       cloud_layer, cloud_opacity: float, cloud_density: float,
                       night_view: bool, temp_units: str,
                       weather_by_city: dict | None,
                       earthquakes: list | None = None,
                       hurricanes: list | None = None,
                       hazard_style: dict | None = None,
                       low_usage: bool = False,
                       view: dict | None = None,
                       pace=None,
                       timings: dict | None = None,
                       max_render_threads: int | None = None,
                       shown: tuple = (0.0, 0.0, 1.0, 1.0)) -> Image.Image:
    """Produce a single (width x height) map image with day/night,
    clouds, hazard overlays, and city markers all applied. Extracted from
    render() so the independent multi-monitor branch can call it once per
    monitor with per-monitor parameters.

    `low_usage`: when True, use cheaper resampling (BILINEAR instead of
    the user's chosen resize filter) for the source map load. Map detail
    (the zoom-driven intermediate size) and sharpening are NOT reduced -
    those affect what's actually visible on a zoomed-in wallpaper, so
    they're not part of this trade. The render worker also caps output
    resolution at 1920 wide in this mode (see gui_worker.py), which is
    where most of its CPU saving actually comes from. See
    `max_render_threads` for a resolution-preserving way to trade render
    time for CPU usage instead.

    `view` (see DEFAULT_VIEW) selects the projection and the sky/space
    decorations. With the default view this renders the classic flat
    equirectangular wallpaper through exactly the original code path;
    any other projection builds a true-2:1 intermediate composite and
    warps it onto the canvas, with all markers routed through the
    projection's own coordinate mapping (far-side points culled).

    `pace` is an optional zero-arg callable invoked between expensive
    stages (the GUI worker uses it to yield/abort mid-render).

    `timings`: optional dict; when passed, wall-clock seconds for each
    named pipeline stage are added to it (accumulated with `+=`, so the
    two halves of a "Globe: Day & Night (Antipode)" render - and repeated
    calls for benchmarking - sum correctly instead of overwriting each
    other). Purely diagnostic - used by the Advanced Graphics benchmark
    to show exactly which stage is slow instead of just an opaque total.

    `max_render_threads`: caps how many of the row-band chunks the heavy
    pipeline stages (day/night compositing, cloud resize, sharpening,
    map loading) run at once - a "max CPU usage" throttle, not a job-size
    change (see the _parallel_* helpers near the top of this file). None
    or 0 uses the built-in default (min(os.cpu_count(), 16)).

    `shown`: the part of the image that ends up on a screen (left, top,
    right, bottom, as fractions), for callers that crop it afterwards."""
    v = dict(DEFAULT_VIEW)
    if view:
        v.update(view)
    _t0 = time.perf_counter()

    def _mark(label: str) -> None:
        nonlocal _t0
        if timings is None:
            return
        now = time.perf_counter()
        timings[label] = timings.get(label, 0.0) + (now - _t0)
        _t0 = now

    # "Globe: Day & Night (Antipode)": two ordinary globe renders side by
    # side - the chosen viewpoint (left) and the point diametrically
    # opposite it (right) - reusing this function unchanged per half so
    # every effect (atmosphere, clouds, markers...) just works.
    if v["projection"] == "globe_antipode":
        left_w = width // 2
        anti_view = dict(v, projection="globe", center_mode="fixed",
                         center_lat=-float(v.get("center_lat", 0.0)))
        left_view = dict(v, projection="globe", center_mode="fixed")
        anti_lon = ((center_lon + 360.0) % 360.0) - 180.0
        args = (cities, when, sub_lat, sub_lon, map_id)
        shared = dict(twilight_width_deg=twilight_width_deg,
                      night_darkness=night_darkness,
                      cloud_layer=cloud_layer, cloud_opacity=cloud_opacity,
                      cloud_density=cloud_density, night_view=night_view,
                      temp_units=temp_units, weather_by_city=weather_by_city,
                      earthquakes=earthquakes, hurricanes=hurricanes,
                      hazard_style=hazard_style, low_usage=low_usage,
                      pace=pace, timings=timings,
                      max_render_threads=max_render_threads)
        left = _render_map_image(left_w, height, *args, center_lon,
                                 view=left_view, **shared)
        right = _render_map_image(width - left_w, height, *args, anti_lon,
                                  view=anti_view, **shared)
        canvas = Image.new("RGB", (width, height))
        canvas.paste(left, (0, 0))
        canvas.paste(right, (left_w, 0))
        return canvas

    zoom = max(projections_module.ZOOM_MIN,
               min(projections_module.ZOOM_MAX, float(v["zoom"])))
    center_lat = max(-90.0, min(90.0, float(v["center_lat"])))
    fill_screen = bool(v["fill_screen"])

    proj = projections_module.resolve(v["projection"])
    if proj.id == "globe" and v["globe_view_distance_km"]:
        proj = projections_module.Globe(float(v["globe_view_distance_km"]))

    # Globe scale modes (see DEFAULT_VIEW). Computed on the unwrapped
    # projection - ObliqueAspect below doesn't carry the perspective
    # attributes. The result multiplies the warp's plane->pixel scale
    # (bypassing the user-zoom clamp; "actual" needs extreme factors).
    globe_scale_mult = 1.0
    if proj.id == "globe":
        scale_mode = v["globe_scale_mode"]
        if scale_mode == "fit_height":
            globe_scale_mult = height / min(width, height)
        elif scale_mode == "fit_width":
            globe_scale_mult = width / min(width, height)
        elif scale_mode == "actual" and getattr(proj, "P", None):
            # Apparent angular radius of the whole planet (its limb) from
            # a camera P Earth-radii from the center: alpha = asin(1/P).
            # A pinhole camera with vertical field of view `fov` maps the
            # screen height to that angle, so the disc's on-screen radius
            # is (h/2) * tan(alpha)/tan(fov/2).
            alpha = math.asin(1.0 / proj.P)
            fov = math.radians(min(160.0, max(0.05,
                                              float(v["globe_view_angle_deg"]))))
            radius_px = (height / 2.0) * math.tan(alpha) / math.tan(fov / 2.0)
            globe_scale_mult = radius_px / (min(width, height) / 2.0)

    # The plain equirectangular fast path fills the screen by stretching;
    # with extend enabled we skip it so the map keeps its true 2:1 shape
    # and the empty bands are filled by continuing the world instead.
    plain_equirect = (proj.id == "equirectangular"
                      and zoom == 1.0 and center_lat == 0.0
                      and not fill_screen)
    pan_y = 0.0
    if center_lat != 0.0:
        # "Straight equator" pans instead of tilting - sensible for flat
        # projections (the map stays unwarped), but on the globe panning
        # just slides the disc off-center and crops it, so the globe
        # always rotates to keep the target latitude centered.
        if v["straight_equator"] and proj.id != "globe":
            result = proj.forward(0.0, math.radians(center_lat))
            if result is not None:
                pan_y = max(-proj.half_h, min(proj.half_h, result[1]))
        else:
            proj = projections_module.ObliqueAspect(proj, center_lat)
    if proj.id == "globe" and v["globe_up"]:
        pan_y = (-float(v["globe_up"]) * height
                 / (min(width, height) / 2.0 * zoom * globe_scale_mult))

    # For the plain (unzoomed, untilted) equirectangular wallpaper the
    # composite IS the output, so work directly at the target size
    # (stretching 2:1 sources to the screen aspect, as this app always
    # has). For any other view the composite is an intermediate world map
    # that gets warped afterwards - that warp needs a true 2:1 source
    # sized to the output; when zoomed in, scale the intermediate up with
    # the zoom (capped, and never beyond the source's own resolution) so
    # the warp magnifies real pixels instead of already-downsampled ones.
    if plain_equirect:
        eq_w, eq_h = width, height
    else:
        eq_h = max(height, width // 2)
        # The warp magnifies the source by the user zoom AND the globe
        # scale multiplier (fit-width on a landscape screen enlarges the
        # disc too) - scale the intermediate up with the product so the
        # result stays sharp, capped and never past source resolution.
        # Same cap regardless of low_usage - map detail isn't part of
        # that trade; low_usage saves time elsewhere (see below) without
        # shrinking the actual map data being rendered.
        eff_zoom = zoom * globe_scale_mult
        if eff_zoom > 1.0:
            eq_h = int(eq_h * min(eff_zoom, 4.0))
        eq_w = eq_h * 2

    if fill_screen:
        fit = "extend" if v["fill_poles"] else "extend_x"
    else:
        fit = "fit"

    # Real view: which part of the world is on the screen, how big, and is
    # there a finer picture of it?
    real_view = _resolve_entry(map_id)[1].get("live", False)
    part = None
    if real_view:
        from . import realview
        realview.note_used()
        if plain_equirect:
            box = (360 * shown[0] - 180, 90 - 180 * shown[3],
                   360 * shown[2] - 180, 90 - 180 * shown[1])
            sharp = width / 360, height / 180
        else:
            box = projections_module.visible_box(
                proj, width, height, fit, pan_y, zoom, globe_scale_mult, shown)
            sharp = (math.radians(projections_module.plane_scale(
                proj, width, height, zoom, globe_scale_mult)),) * 2
        if box is not None and v["wallpaper"]:
            realview.note_area(when, box[0] + center_lon, box[1],
                               box[2] + center_lon, box[3],
                               max(sharp) / v["supersample"])
        if box is not None and v["real_view_detail"]:
            part = _real_view_part(
                box, sharp, center_lon, sub_lat, sub_lon, night_view,
                v["night_light_brightness"], max_render_threads)
        if part is not None and not plain_equirect:
            picture, west, north, per_x, per_y, rim = part
            left = (box[0] - west) % 360
            if (left >= rim and left + box[2] - box[0] <= picture.shape[1] / per_x - rim
                    and box[3] <= north - rim
                    and box[1] >= north - picture.shape[0] / per_y + rim):
                eq_w, eq_h = 2048, 1024  # none of the world picture shows
        _mark("close_up")

    filter_name = "bilinear" if low_usage else v["resize_filter"]
    day_img, night_img = _load_maps_at(map_id, eq_w, eq_h,
                                       cap_to_source=not plain_equirect,
                                       filter_name=filter_name,
                                       max_workers=max_render_threads)
    _mark("load_maps")
    if pace is not None:
        pace()

    moon_lat = moon_lon = None
    moon_illum = 0.0
    if v["moon_glow_intensity"] > 0 or v["show_moon_marker"]:
        moon_lat, moon_lon = sublunar_point(when)
        moon_illum = illuminated_fraction(moon_phase(when))

    day_night_mask = None
    if real_view:
        composite = _composite_real_view(
            day_img, night_img, sub_lat, sub_lon, night_view,
            v["night_light_brightness"], max_render_threads)
        cloud_layer = None  # the clouds are in the pictures
    elif night_view:
        # Computed once here (rather than letting _composite_day_night
        # compute its own internally) so the identical mask needed below
        # for the cloud night-darken layer doesn't pay for a second,
        # equally expensive O(w*h) _day_night_mask call.
        day_night_mask = _day_night_mask(
            *day_img.size, sub_lat, sub_lon, twilight_width_deg,
            max_workers=max_render_threads)
        composite = _composite_day_night(
            day_img, night_img, sub_lat, sub_lon, twilight_width_deg,
            night_darkness, twilight_glow=v["twilight_glow"],
            night_light_brightness=v["night_light_brightness"],
            moon_lat=moon_lat, moon_lon=moon_lon, moon_illum=moon_illum,
            moon_glow_intensity=v["moon_glow_intensity"],
            mask=day_night_mask, max_workers=max_render_threads)
    else:
        composite = day_img.convert("RGB")
    _mark("day_night_composite")
    if pace is not None:
        pace()

    night_mask_for_clouds = None
    if (cloud_layer is not None and night_view
            and v["night_cloud_darken"] > 0):
        # Same day/night mask used for the composite blend above, rolled
        # below to match the re-centered composite so clouds darken in
        # place.
        night_mask_for_clouds = day_night_mask

    composite = _roll_longitude(composite, center_lon)
    composite = _parallel_filter(
        composite, ImageFilter.UnsharpMask(radius=1.5, percent=60, threshold=2),
        pad=12, max_workers=max_render_threads)
    _mark("recenter_sharpen")
    if pace is not None:
        pace()

    if cloud_layer is not None:
        if night_mask_for_clouds is not None:
            night_mask_for_clouds = _roll_array_longitude(
                night_mask_for_clouds, center_lon, composite.size[0])
        composite = _apply_clouds(composite, cloud_layer, center_lon,
                                   cloud_opacity, cloud_density,
                                   night_mask=night_mask_for_clouds,
                                   night_darken=v["night_cloud_darken"],
                                   max_workers=max_render_threads)
        _mark("clouds")

    if plain_equirect:
        final = composite
        if part is not None:
            projections_module.lay_on_flat(final, part)
            _mark("close_up")

        def xy_fn(lon: float, lat: float):
            return _lonlat_to_xy(lon, lat, width, height, center_lon)
    else:
        background = tuple(v["background"])
        background_layer = None
        if v["show_stars"]:
            background_layer = _star_field(width, height,
                                            float(v["star_density"]),
                                            background)
            _mark("star_field")
        # The warp grid only depends on these view parameters, so repeat
        # renders of an unchanged view can reuse it (projections caches
        # per cache_key). The perspective distance and scale multiplier
        # MUST be part of the key: a Globe at 400 km and one at lunar
        # distance both report id "globe", and reusing the grid across a
        # distance change was exactly the "preview doesn't update" bug.
        warp_key = (proj.id, round(center_lat, 3), round(zoom, 3), fit,
                    round(pan_y, 4), width, height,
                    round(float(v["globe_view_distance_km"]), 1),
                    round(globe_scale_mult, 6))
        final, to_xy = projections_module.reproject(
            composite, proj, width, height, background, background_layer,
            zoom=zoom, fit=fit, pan_y=pan_y, sampling=v["warp_sampling"],
            pace=pace, cache_key=None if v["one_off"] else warp_key,
            scale_mult=globe_scale_mult,
            part=part)
        _mark("projection_warp")

        def xy_fn(lon: float, lat: float):
            rel_lon = ((lon - center_lon + 180) % 360) - 180
            return to_xy(rel_lon, lat)

        if proj.id == "globe" and v["atmosphere_glow"]:
            # Same plane->pixels factor reproject used (globe half_w = 1),
            # and sun coords relative to the map center like everything
            # sampled through proj.inverse.
            glow_scale = min(width, height) / 2.0 * zoom * globe_scale_mult
            rel_sub_lon = ((sub_lon - center_lon + 180) % 360) - 180
            # With a straight-equator pan the disc center sits below/above
            # the canvas center by the pan distance.
            final = _draw_globe_atmosphere(
                final, proj, sub_lat, rel_sub_lon, width / 2.0,
                height / 2.0 + pan_y * glow_scale, glow_scale,
                float(v["atmosphere_glow_intensity"]))
            _mark("atmosphere_glow")

    # Hazard overlays sit above clouds (so a quake isn't hidden under an
    # opaque cloud) but below city markers (so your labelled cities stay
    # legible on top).
    final = _draw_hazards(final, xy_fn, earthquakes, hurricanes,
                          hazard_style, text_scale=v["text_scale"])
    _mark("hazards")

    final = _draw_city_markers(final, cities, when.astimezone(),
                                xy_fn, temp_units=temp_units,
                                weather_by_city=weather_by_city,
                                text_scale=v["text_scale"])
    _mark("city_markers")

    if v["show_sun_marker"] or v["show_moon_marker"]:
        if moon_lat is None:
            moon_lat, moon_lon = sublunar_point(when)
        final = _draw_sky_markers(final, xy_fn, sub_lat, sub_lon,
                                   moon_lat, moon_lon,
                                   v["show_sun_marker"], v["show_moon_marker"])
        _mark("sky_markers")
    return final


def _render_monitor_view(monitor, monitor_config: dict, global_center_lon: float,
                          global_center_lat: float, cities: list[dict],
                          when: datetime, sub_lat: float, sub_lon: float,
                          map_id: str, twilight_width_deg: float,
                          night_darkness: float, cloud_layer,
                          cloud_opacity: float, cloud_density: float,
                          night_view: bool, temp_units: str,
                          weather_by_city: dict | None,
                          earthquakes: list | None = None,
                          hurricanes: list | None = None,
                          hazard_style: dict | None = None,
                          low_usage: bool = False,
                          view: dict | None = None,
                          pace=None,
                          max_render_threads: int | None = None) -> Image.Image:
    """Render a single monitor's view in "independent" mode, sized to
    that monitor's exact pixel dimensions.

    Per-monitor settings (zoom, focal lon/lat, void fill) come from
    `monitor_config`; anything missing falls back to the global setting,
    so switching mirror → independent doesn't blank a monitor that has
    no explicit config yet.

    Zoom > 1: render bigger than the monitor and centre-crop (shows less
    of the world, in more detail).
    Zoom < 1: render smaller than the monitor and pad with the monitor's
    own void fill (per-monitor colour/image applies here).
    Zoom = 1: render at monitor size, no cropping or padding.
    """
    zoom = monitor_config.get("zoom", 1.0)
    m_lon = monitor_config.get("center_lon", global_center_lon)
    m_lat = monitor_config.get("center_lat", global_center_lat)
    tile_map = bool(monitor_config.get("tile_map", False))
    mw, mh = monitor.width, monitor.height
    # Per-monitor position offset (from that monitor's map_pos_x/y
    # spinboxes). Stored in the config as PIXELS relative to the real
    # monitor size; here we convert to a fraction of THIS render's size
    # so it works at both preview and full resolution. If the caller
    # passed a _ScaledMonitor proxy, mw/mh are already the preview-scaled
    # dimensions; the fraction stays correct because we divide by the
    # same reference the pixel value was entered against (the real
    # monitor size, stored on the underlying Monitor).
    real_w = getattr(monitor, "_m", monitor).width
    real_h = getattr(monitor, "_m", monitor).height
    pos_x_frac = monitor_config.get("map_pos_x", 0) / max(1, real_w)
    pos_y_frac = monitor_config.get("map_pos_y", 0) / max(1, real_h)

    # ---- Tile-map branch ------------------------------------------
    # Render the map at its natural 2:1 equirectangular aspect fit to
    # the monitor's HEIGHT (not stretched to the monitor's width) and
    # then paste-tile it horizontally across the monitor. This is what
    # the user wants for ultrawides: no distortion, and the horizontal
    # blank space that "fit to height" would otherwise leave is filled
    # with more map instead of void. Vertical placement, focal lat,
    # position offsets, and void fill still all apply below.
    if tile_map:
        fit_h_native = max(1, int(round(mh * zoom)))
        fit_w_native = fit_h_native * 2
        img = _render_map_image(
            fit_w_native, fit_h_native, cities, when, sub_lat, sub_lon,
            map_id, m_lon, twilight_width_deg, night_darkness,
            cloud_layer, cloud_opacity, cloud_density,
            night_view, temp_units, weather_by_city,
            earthquakes, hurricanes, hazard_style,
            low_usage=low_usage, view=view, pace=pace,
            max_render_threads=max_render_threads)
        off_x = int(round(pos_x_frac * mw))
        off_y = int(round(pos_y_frac * mh))
        canvas = _load_void_fill(
            monitor_config.get("void_fill_color", "#000000"),
            monitor_config.get("void_fill_image"),
            (mw, mh))
        base_y = (mh - fit_h_native) // 2 \
                 + int(round(m_lat / 90.0 * (mh - fit_h_native) / 2)) + off_y
        base_x = (mw - fit_w_native) // 2 + off_x
        canvas.paste(img, (base_x, base_y))
        # Tile horizontally left and right until the monitor is covered.
        x = base_x - fit_w_native
        while x + fit_w_native > 0:
            canvas.paste(img, (x, base_y))
            x -= fit_w_native
        x = base_x + fit_w_native
        while x < mw:
            canvas.paste(img, (x, base_y))
            x += fit_w_native
        return canvas

    render_w = max(1, int(round(mw * zoom)))
    render_h = max(1, int(round(mh * zoom)))

    # Offset in pixels for this render's canvas.
    off_x = int(round(pos_x_frac * mw))
    off_y = int(round(pos_y_frac * mh))
    shown = (0.0, 0.0, 1.0, 1.0)
    if zoom > 1.0:
        # Centre-crop to monitor size; latitude focal shifts the crop
        # window vertically, and the position offset shifts it further.
        crop_x = (render_w - mw) // 2 - off_x
        crop_y = (render_h - mh) // 2 - int(round(m_lat / 90.0 * (render_h - mh) / 2)) - off_y
        crop_x = max(0, min(render_w - mw, crop_x))
        crop_y = max(0, min(render_h - mh, crop_y))
        shown = (crop_x / render_w, crop_y / render_h,
                 (crop_x + mw) / render_w, (crop_y + mh) / render_h)

    img = _render_map_image(render_w, render_h, cities, when, sub_lat, sub_lon,
                             map_id, m_lon, twilight_width_deg, night_darkness,
                             cloud_layer, cloud_opacity, cloud_density,
                             night_view, temp_units, weather_by_city,
                             earthquakes, hurricanes, hazard_style,
                             low_usage=low_usage, view=view, pace=pace,
                             max_render_threads=max_render_threads, shown=shown)

    if zoom > 1.0:
        img = img.crop((crop_x, crop_y, crop_x + mw, crop_y + mh))
    elif zoom < 1.0:
        # Pad to monitor size with the monitor's void fill; the offset
        # shifts the pasted map, so an offset > 0 leaves void on the
        # opposite side (map_pos_y=100 → 100px void bar at the top).
        void = _load_void_fill(monitor_config.get("void_fill_color", "#000000"),
                                 monitor_config.get("void_fill_image"),
                                 (mw, mh))
        paste_x = (mw - render_w) // 2 + off_x
        paste_y = (mh - render_h) // 2 + int(round(m_lat / 90.0 * (mh - render_h) / 2)) + off_y
        void.paste(img, (paste_x, paste_y))
        img = void
    elif off_x != 0 or off_y != 0:
        # Zoom == 1.0 with an offset: the map is monitor-sized and we
        # shift it by (off_x, off_y), void-filling whatever's exposed.
        void = _load_void_fill(monitor_config.get("void_fill_color", "#000000"),
                                 monitor_config.get("void_fill_image"),
                                 (mw, mh))
        void.paste(img, (off_x, off_y))
        img = void
    return img


def _apply_monitor_overlay(img: Image.Image, layout, out_w: int, out_h: int,
                            map_rect: tuple | None = None) -> Image.Image:
    """Dim any part of `img` that doesn't overlap a physical monitor,
    outline each monitor with a subtle border, and (if `map_rect` is
    provided) draw a red outline around the map area itself. Used only
    for the in-app preview so the user can see, in one glance, which
    parts of the map will land on which screen - and where mismatched-
    monitor gaps leave map content off-screen. The red map outline
    matches the edit widget's red box visual language, so the two
    previews look and read the same. Purely visual, never applied to
    the real wallpaper output."""
    scale_x = out_w / max(1, layout.virtual_width)
    scale_y = out_h / max(1, layout.virtual_height)

    # 1. Build a mask that is opaque (255) inside every monitor and 0
    #    everywhere else. Anywhere the mask is 0 will be dimmed.
    mask = Image.new("L", (out_w, out_h), 0)
    mdraw = ImageDraw.Draw(mask)
    rects = []
    for m in layout.monitors:
        lx = int(round((m.x - layout.virtual_x) * scale_x))
        ly = int(round((m.y - layout.virtual_y) * scale_y))
        rw = max(1, int(round(m.width * scale_x)))
        rh = max(1, int(round(m.height * scale_y)))
        rects.append((lx, ly, lx + rw, ly + rh, m))
        mdraw.rectangle([lx, ly, lx + rw - 1, ly + rh - 1], fill=255)

    # 2. Build a much dimmer copy of the image. Compose original + dim
    #    version using the mask so monitor areas stay bright and the
    #    out-of-bounds areas become clearly-inactive at a glance.
    darkened = Image.eval(img.convert("RGB"), lambda v: v // 6)
    composited = Image.composite(img.convert("RGB"), darkened, mask)

    # 3. Draw a soft outline around every monitor + a numbered corner
    #    badge that matches the badges the Displays-tab edit widget
    #    draws in the same corner. Same numbers in the same positions
    #    in both views means any mismatch between preview and edit
    #    widget is immediately obvious ("monitor 2 is at the top-right
    #    here but bottom-left over there" - now visible at a glance).
    d = ImageDraw.Draw(composited)
    line_w = max(1, out_w // 900)
    badge_font = _load_font(max(11, out_w // 90))
    for lx, ly, rx, ry, m in rects:
        # Primary monitor gets a subtly warmer outline than secondaries -
        # a small extra cue that also matches the edit widget's red vs
        # grey "1" and "2" badge colours.
        outline_color = ((255, 100, 100) if m.is_primary
                         else (230, 230, 230))
        d.rectangle([lx, ly, rx - 1, ry - 1],
                    outline=outline_color, width=line_w)
        # Badge: small filled rect in the top-left of the monitor with
        # its 1-based index, so it lines up visually with the edit
        # widget which does exactly the same thing.
        badge_bg = ((200, 40, 40) if m.is_primary else (90, 90, 100))
        bx = lx + 3
        by = ly + 3
        bw = max(14, out_w // 80)
        bh = max(14, out_w // 80)
        d.rectangle([bx, by, bx + bw, by + bh], fill=badge_bg)
        # Center the number inside the badge.
        num_text = str(m.index + 1)
        try:
            tb = d.textbbox((0, 0), num_text, font=badge_font)
            tw = tb[2] - tb[0]
            th = tb[3] - tb[1]
        except Exception:
            tw, th = 8, 12
        d.text((bx + (bw - tw) / 2, by + (bh - th) / 2 - 1),
               num_text, font=badge_font, fill=(255, 255, 255))

    # 4. (Previously drew a red map-area outline here to mirror the edit
    #    widget's red box. Removed - the outline was redundant now that
    #    the tiled/void behaviour makes the map's extent obvious, and it
    #    was drawing a distracting rectangle across otherwise-clean map
    #    content.)
    return composited


class _ScaledMonitor:
    """Wraps a Monitor with proportionally-scaled dimensions, so a low-
    resolution preview can render each monitor's independent view at a
    matching low-res size without touching the real Monitor object."""
    __slots__ = ("_m", "width", "height")
    def __init__(self, m, sx: float, sy: float):
        self._m = m
        self.width = max(1, int(round(m.width * sx)))
        self.height = max(1, int(round(m.height * sy)))
    # Delegate everything else to the underlying monitor.
    def __getattr__(self, name):
        return getattr(self._m, name)


def render(output_path: str | Path, width: int, height: int,
           cities: list[dict], when: datetime | None = None,
           map_id: str = "blue_marble_july", center_lon: float = 0.0,
           twilight_width_deg: float = 7.0,
           night_darkness: float = 0.85,
           cloud_layer: Image.Image | None = None,
           cloud_opacity: float = 0.35,
           cloud_density: float = 1.0,
           night_view: bool = True,
           temp_units: str = "C",
           weather_by_city: dict | None = None,
           # --- Multi-monitor (Phase 2.6) ---
           center_lat: float = 0.0,
           monitors_mode: str = "mirror",
           monitor_layout=None,  # earthwall.monitors.MonitorLayout | None
           map_zoom: float = 1.0,
           # Explicit map placement inside the virtual desktop. 0/0 =
           # "auto-centre" (the default). Any non-zero value pins the
           # map's top-left corner at those pixel coordinates - what the
           # Displays tab position spinboxes write.
           map_pos_x: int = 0,
           map_pos_y: int = 0,
           # Tile the equirectangular map horizontally to fill blank
           # horizontal space instead of showing the void fill. Great
           # for ultrawide monitors where a natural-aspect 2:1 map
           # otherwise leaves black bars on the sides. Vertical tiling
           # isn't offered - the poles would repeat, which nobody wants.
           tile_map: bool = False,
           void_fill_color: str = "#000000",
           void_fill_image: str | None = None,
           # Full per-monitor config dict (only read in independent mode).
           # Keyed by monitor index as a string, matching monitors.py.
           monitor_configs: dict | None = None,
           # --- Hazard overlays ---
           earthquakes: list | None = None,
           hurricanes: list | None = None,
           hazard_style: dict | None = None,
           # When True (only used for the in-app preview), dim any part
           # of the composed image that doesn't land on a physical
           # monitor, and outline each monitor - so the preview reads as
           # "this is what will actually appear on my screens" instead
           # of showing the full compose canvas as if it were one flat
           # display. Only meaningful in span/independent mode with a
           # layout.
           preview_show_monitor_overlay: bool = False,
           # When True: use cheaper resampling for the source map load
           # (see _render_map_image's `low_usage` docstring - map detail
           # and sharpening are unaffected). The render worker also caps
           # output resolution at 1920 wide in this mode.
           low_usage: bool = False,
           # --- View layer (projections / viewpoints, see DEFAULT_VIEW) ---
           view: dict | None = None,
           # Optional zero-arg callable invoked between expensive stages
           # (the GUI worker uses it to yield/abort mid-render).
           pace=None,
           # Render supersample times larger, then downscale to the real
           # size before saving - anti-aliases every hard edge (globe
           # limb, projection outlines, markers). 1.0 = off.
           supersample: float = 1.0,
           downscale_filter: str = "lanczos",
           # Caps how many row-band chunks the heavy pipeline stages run
           # at once - a "max CPU usage" throttle (see _render_map_image's
           # docstring). None/0 = built-in default.
           max_render_threads: int | None = None) -> None:
    """Render one wallpaper frame and save it to `output_path`.

    Modes:
      - "mirror" (default, back-compat): single image at (width, height).
      - "span": one map spanning the whole virtual desktop, honouring
        zoom / focal / void fill / explicit position.
      - "independent": each monitor renders its own view using its own
        per-monitor config (zoom, focal, void fill). Uncovered gaps
        between monitors (diagonal layouts) use the global void fill.

    `view` selects the projection and sky decorations, and its
    center_mode can put the camera over the sun/moon/a hurricane/another
    planet's sub-point instead of the fixed center_lon/center_lat.
    """
    when = when or datetime.now().astimezone()
    sub_lat, sub_lon = subsolar_point(when)

    # Supersampling: compose everything at an enlarged size and downscale
    # to the requested size just before saving.
    supersample = max(1.0, min(4.0, float(supersample)))
    out_w, out_h = width, height
    if supersample > 1.0:
        width = round(width * supersample)
        height = round(height * supersample)
        view = dict(view or {}, supersample=supersample)

    # Resolve a tracking center_mode into concrete coordinates once, up
    # front, so every monitor mode below sees the same resolved center.
    if view:
        mode_lon, follow_lat, dist_km = resolve_view_center(
            view, when, hurricanes)
        if mode_lon is not None:
            center_lon = mode_lon
        lat_mode = view.get("lat_mode", "custom")
        if lat_mode == "equator":
            view = dict(view, center_lat=0.0)
            center_lat = 0.0
        elif lat_mode == "object" and follow_lat is not None:
            view = dict(view, center_lat=follow_lat)
            center_lat = follow_lat
        if dist_km:
            # view_<body> modes bring their own real current distance.
            view = dict(view, globe_view_distance_km=dist_km)

    has_layout = (monitor_layout is not None and monitor_layout.virtual_width > 0)
    is_independent = monitors_mode == "independent" and has_layout
    # "span" covers both the explicit span mode AND mirror mode when a
    # layout was supplied because the user set a zoom/offset the flat
    # mirror render can't express. In that case we compose the single
    # map onto the virtual-desktop canvas so zoom / map_pos_x / map_pos_y
    # take effect (they're otherwise ignored by the flat render).
    is_span = (has_layout and not is_independent
               and monitors_mode in ("span", "mirror"))

    # Map placement rect in output-canvas pixels (map_x, map_y, map_w,
    # map_h). Populated by whichever branch runs and passed to the
    # preview overlay so it can draw a red outline showing exactly where
    # the map lands - matches the edit widget's red box visual language,
    # so the two previews look and read the same.
    map_rect_for_overlay: tuple[int, int, int, int] | None = None

    # ---- Independent mode: render each monitor separately ----
    if is_independent:
        # Scale monitor rects to fit the requested output size (usually
        # matches the virtual desktop, but for the low-res preview it
        # doesn't - and rendering the full virtual desktop for every
        # preview tick would be needlessly slow).
        scale_x = width / max(1, monitor_layout.virtual_width)
        scale_y = height / max(1, monitor_layout.virtual_height)
        virtual_w, virtual_h = width, height
        canvas = _load_void_fill(void_fill_color, void_fill_image,
                                   (virtual_w, virtual_h))
        cfgs = monitor_configs or {}
        for m in monitor_layout.monitors:
            cfg = cfgs.get(str(m.index), {})
            # Scale each monitor's rendered image proportionally.
            scaled_m = _ScaledMonitor(m, scale_x, scale_y)
            mon_img = _render_monitor_view(
                scaled_m, cfg, center_lon, center_lat, cities, when, sub_lat, sub_lon,
                map_id, twilight_width_deg, night_darkness, cloud_layer,
                cloud_opacity, cloud_density, night_view, temp_units,
                weather_by_city, earthquakes, hurricanes, hazard_style,
                low_usage=low_usage, view=view, pace=pace,
                max_render_threads=max_render_threads,
            )
            lx = int(round((m.x - monitor_layout.virtual_x) * scale_x))
            ly = int(round((m.y - monitor_layout.virtual_y) * scale_y))
            canvas.paste(mon_img, (lx, ly))
        composite = canvas

    # ---- Span mode: one map across the whole virtual desktop ----
    elif is_span:
        # Render at the CALLER's requested size (width, height), not the
        # layout's virtual size. The layout's job here is to give us the
        # semantics (single-image span vs per-monitor, and the aspect
        # ratio to render at); the actual pixel dimensions come from the
        # caller so previews stay small/fast and full renders stay full-
        # sized. Position offsets are fractions of the output, so the
        # same offset produces a proportionally identical result at
        # every resolution.
        #
        # The MAP itself is drawn at its natural 2:1 equirectangular
        # aspect ratio - stretching it to fit an odd virtual-desktop
        # aspect (very wide multi-monitor setups, portrait orientations)
        # would squash the world. Instead, at zoom 1.0 we fit the map
        # into the desktop preserving 2:1, and any leftover area is
        # filled with the void colour/image. Zoom scales from there:
        # zoom > 1 makes the map larger than that fit (spills off the
        # edges), zoom < 1 makes it smaller (more void showing).
        virtual_w, virtual_h = width, height
        fit_w = min(virtual_w, virtual_h * 2)
        fit_h = fit_w // 2
        map_w = max(1, int(round(fit_w * map_zoom)))
        map_h = max(1, int(round(fit_h * map_zoom)))
        if map_pos_x != 0 or map_pos_y != 0:
            map_x = int(round(map_pos_x * virtual_w)) + (virtual_w - map_w) // 2
            map_y = int(round(map_pos_y * virtual_h)) + (virtual_h - map_h) // 2
        else:
            map_x = (virtual_w - map_w) // 2
            map_y = (virtual_h - map_h) // 2 + int(round(center_lat / 90.0 * map_h / 2))
        # (Tiled copies of the map aren't counted.)
        shown = (min(1.0, max(0.0, -map_x / map_w)),
                 min(1.0, max(0.0, -map_y / map_h)),
                 min(1.0, max(0.0, (virtual_w - map_x) / map_w)),
                 min(1.0, max(0.0, (virtual_h - map_y) / map_h)))
        map_img = _render_map_image(
            map_w, map_h, cities, when, sub_lat, sub_lon, map_id, center_lon,
            twilight_width_deg, night_darkness, cloud_layer, cloud_opacity,
            cloud_density, night_view, temp_units, weather_by_city,
            earthquakes, hurricanes, hazard_style, low_usage,
            view=view, pace=pace, max_render_threads=max_render_threads,
            shown=shown,
        )
        composite = _compose_multi_monitor(
            map_img, virtual_w, virtual_h, map_w, map_h, map_x, map_y,
            void_fill_color, void_fill_image, tile_map=tile_map,
        )
        map_rect_for_overlay = (map_x, map_y, map_w, map_h)

    # ---- Mirror mode (default): classic single-image render ----
    else:
        composite = _render_map_image(
            width, height, cities, when, sub_lat, sub_lon, map_id, center_lon,
            twilight_width_deg, night_darkness, cloud_layer, cloud_opacity,
            cloud_density, night_view, temp_units, weather_by_city,
            earthquakes, hurricanes, hazard_style, low_usage,
            view=view, pace=pace, max_render_threads=max_render_threads,
        )

    # Moon-phase icon: a corner-of-the-whole-wallpaper decoration, drawn
    # once on the fully-composed image so "top right" means the top right
    # of the final wallpaper in every monitor mode (and both antipode
    # halves), never a corner of some sub-render.
    if view and view.get("show_moon"):
        composite = draw_moon_overlay(
            composite, when, view.get("moon_position", "top_right"))

    # Preview-only overlay: dim off-monitor areas and outline monitors so
    # the preview shows exactly which parts of the composed image will
    # actually land on a physical screen.
    if preview_show_monitor_overlay and monitor_layout is not None \
            and (is_span or is_independent):
        composite = _apply_monitor_overlay(composite, monitor_layout,
                                            width, height,
                                            map_rect_for_overlay)

    if supersample > 1.0:
        resample = RESIZE_FILTERS.get(downscale_filter, Image.LANCZOS)
        composite = _parallel_resize(composite, (out_w, out_h), resample, max_render_threads)

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Atomic write: render to a temp file, then rename over the target.
    # The desktop environment watches/reads the target path - writing it
    # in place means it can reload a half-written file mid-save, which
    # shows up as the wallpaper blinking to black during every update.
    # os.replace() is atomic on the same filesystem, so readers only ever
    # see either the complete old image or the complete new one.
    suffix = output_path.suffix.lower()
    fmt = {".jpg": "JPEG", ".jpeg": "JPEG", ".bmp": "BMP"}.get(suffix, "PNG")
    tmp_path = output_path.with_name(output_path.name + ".tmp")
    if fmt == "JPEG":
        composite.save(tmp_path, format=fmt, quality=90)
    else:
        composite.save(tmp_path, format=fmt)
    os.replace(tmp_path, output_path)
