"""
Builds the live cloud layer ourselves, from raw weather-satellite data.

Source: NOAA's GMGSI (Global Mosaic of Geostationary Satellite Imagery), a
global picture stitched together every hour from the US, European and
Japanese geostationary satellites and published about 40 minutes after the
hour on Amazon's open-data program (bucket "noaa-gmgsi-pds": public domain,
no account or key). Two of its channels are used:

  LW   longwave infrared: how cold whatever the satellite sees is. Works
       day and night; high cloud is cold.
  VIS  visible light: how bright it is. Daylight side only, but shows the
       low, warm cloud that infrared can't tell from the sea below it.

Neither is a cloud map by itself: Siberia in winter is as cold as a cloud
top, and snow and desert are as bright as one. (The ready-made map in
clouds.py paints most of the winter hemisphere white for that reason.) So
each picture is compared with what the SAME place looks like without cloud,
worked out from the last HISTORY_DAYS days at the same time of day: the
warmest / darkest it has been. Only what is clearly colder or brighter than
that is drawn.

The clear-sky pictures are kept for every third hour (SLOT_HOURS) and
blended to the hour in question. The first run downloads two slots'
history (~250 MB) and the rest arrives over the first day (~1 GB in all);
after that it's the hourly pair of pictures, ~16 MB.

The mosaic ends at 72.7 degrees north and south, where geostationary
satellites stop seeing anything useful; the caps beyond are filled with a
mirror image, so cloud there is decoration, not data.
"""
from __future__ import annotations

import datetime as dt
import math
import os
import re
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path

import numpy as np
import requests
from PIL import Image, ImageFilter

BUCKET_URL = "https://noaa-gmgsi-pds.s3.amazonaws.com/"
CACHE_DIR = Path.home() / ".cache" / "earthwall" / "clouds-noaa"
LAND_MASK_PATH = Path(__file__).resolve().parent.parent / "assets" / "land_mask.png"

OUT_W, OUT_H = 4096, 2048    # finished layer
HIST_W, HIST_H = 2048, 1024  # clear-sky history
SLOT_HOURS = 3
HISTORY_DAYS = 8
MIN_HISTORY = 4              # fewer days than this isn't a clear-sky picture
LAT_LIMIT = 72.4
_UTC = dt.timezone.utc


class CloudSourceError(Exception):
    """No usable picture could be fetched or built."""


# ---------------------------------------------------------------- fetching

def _find_key(product: str, when: dt.datetime, timeout: float) -> str | None:
    resp = requests.get(BUCKET_URL, timeout=timeout, params={
        "list-type": 2,
        "prefix": f"GMGSI_{product}/{when:%Y/%m/%d/%H}/"})
    resp.raise_for_status()
    keys = re.findall(r"<Key>([^<]+\.nc)</Key>", resp.text)
    return keys[-1] if keys else None


def latest_time(timeout: float = 10.0) -> dt.datetime:
    """The newest hour NOAA has published both channels for (a couple of
    ~1 KB requests)."""
    hour = dt.datetime.now(_UTC).replace(minute=0, second=0, microsecond=0)
    for back in range(12):
        when = hour - dt.timedelta(hours=back)
        if (_find_key("LW", when, timeout)
                and _find_key("VIS", when, timeout)):
            return when
    raise CloudSourceError("NOAA has published nothing in the last 12 hours")


def _download(product: str, when: dt.datetime, timeout: float) -> np.ndarray:
    """One picture as an OUT_H x OUT_W equirectangular uint8 array, north up,
    starting at 180 W. Missing pixels are filled from their surroundings."""
    import h5py  # deferred: the app must still start without it

    key = _find_key(product, when, timeout)
    if key is None:
        raise CloudSourceError(f"no {product} picture for {when:%Y-%m-%d %H}Z")
    resp = requests.get(BUCKET_URL + key, timeout=timeout * 4)
    resp.raise_for_status()
    with h5py.File(BytesIO(resp.content), "r") as f:
        data = f["data"][0].astype(np.float32)
        lat = f["lat"][:, 0].astype(np.float64)
        lon = f["lon"][0].astype(np.float64)

    bad = (data < 0) | (data > 255)
    if product == "LW":
        # Holes come as 255, with a smeared edge in the far north. Nothing is
        # colder than 168 K (250), nor, away from the tropics, than 203 K.
        far = np.abs(lat)[:, None] > 60
        bad |= (data >= 250) | (far & (data >= 215))
        if bad.any():
            grown = Image.fromarray(bad.astype(np.uint8) * 255)
            bad = np.asarray(grown.filter(ImageFilter.MaxFilter(9))) > 0
    if bad.mean() > 0.2:
        raise CloudSourceError(f"{product} {when:%Y-%m-%d %H}Z is mostly holes")
    if bad.any():
        data = _fill_holes(data, bad)
    return _to_equirect(data, lat, lon)


def _fill_holes(data: np.ndarray, bad: np.ndarray) -> np.ndarray:
    good = Image.fromarray(np.where(bad, 0, 1).astype(np.float32), "F")
    vals = Image.fromarray(np.where(bad, 0, data).astype(np.float32), "F")
    size = (data.shape[1], data.shape[0])
    out = data.copy()
    left = bad.copy()
    for step in (8, 32, 128, 512):  # widen until every hole has neighbours
        small = (max(1, size[0] // step), max(1, size[1] // step))
        w = np.asarray(good.resize(small, Image.BOX).resize(size, Image.BILINEAR))
        v = np.asarray(vals.resize(small, Image.BOX).resize(size, Image.BILINEAR))
        ok = left & (w > 0.05)
        out[ok] = v[ok] / w[ok]
        left &= ~ok
        if not left.any():
            break
    out[left] = float(data[~bad].mean())
    return out


def _to_equirect(data: np.ndarray, lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    """The mosaic is on a Mercator grid whose first column is 180 E."""
    order = np.argsort(np.where(lon > 179.95, lon - 360.0, lon))
    data = data[:, order]
    lon = np.sort(np.where(lon > 179.95, lon - 360.0, lon))
    if lat[0] < lat[-1]:
        data, lat = data[::-1], lat[::-1]

    y = 90.0 - (np.arange(OUT_H) + 0.5) * 180.0 / OUT_H
    y = np.where(y > LAT_LIMIT, 2 * LAT_LIMIT - y, y)
    y = np.where(y < -LAT_LIMIT, -2 * LAT_LIMIT - y, y)
    rows = np.interp(-y, -lat, np.arange(lat.size))
    x = -180.0 + (np.arange(OUT_W) + 0.5) * 360.0 / OUT_W
    cols = np.interp(x, lon, np.arange(lon.size))

    r0 = np.clip(rows.astype(int), 0, lat.size - 2)
    fr = (rows - r0).astype(np.float32)[:, None]
    c0 = np.clip(cols.astype(int), 0, lon.size - 2)
    fc = (cols - c0).astype(np.float32)[None, :]
    band = data[r0] * (1 - fr) + data[r0 + 1] * fr
    grid = band[:, c0] * (1 - fc) + band[:, c0 + 1] * fc
    return np.clip(grid + 0.5, 0, 255).astype(np.uint8)


# ----------------------------------------------------------- clear-sky history

def _history_path(product: str, when: dt.datetime) -> Path:
    return CACHE_DIR / f"{product}_{when:%Y%m%d%H}.png"


def _save_history(product: str, when: dt.datetime, grid: np.ndarray) -> None:
    path = _history_path(product, when)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    Image.fromarray(grid).resize((HIST_W, HIST_H), Image.BOX).save(tmp, "PNG")
    os.replace(tmp, path)


def _prune_history(now: dt.datetime) -> None:
    oldest = now - dt.timedelta(days=HISTORY_DAYS + 1)
    for path in CACHE_DIR.glob("*_*.png"):
        try:
            when = dt.datetime.strptime(
                path.stem.split("_")[1], "%Y%m%d%H").replace(tzinfo=_UTC)
            if when < oldest:
                path.unlink()
        except (ValueError, OSError):
            continue


def _ensure_history(slots: list[dt.datetime], timeout: float) -> None:
    """Fetch whatever the clear-sky pictures of these slots still lack."""
    wanted = [(product, slot - dt.timedelta(days=d))
              for slot in slots for d in range(1, HISTORY_DAYS + 1)
              for product in ("LW", "VIS")]
    missing = [job for job in wanted if not _history_path(*job).exists()]

    def fetch(job):
        try:
            _save_history(*job, _download(*job, timeout))
        except Exception:
            pass  # NOAA skips an hour now and then; the other days cover it

    if missing:
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(fetch, missing))


def _clear_sky(product: str, slot: dt.datetime) -> np.ndarray:
    """The second lowest value of the last days, per pixel. In both channels
    low = no cloud (warm ground / dark ground); second, so that one bad
    picture can't set it."""
    days = []
    for d in range(1, HISTORY_DAYS + 1):
        try:
            with Image.open(_history_path(product, slot - dt.timedelta(days=d))) as im:
                days.append(np.asarray(im.convert("L")))
        except Exception:
            continue
    if len(days) < MIN_HISTORY:
        raise CloudSourceError(f"only {len(days)} days of {product} history")
    return np.partition(np.stack(days), 1, axis=0)[1]


# ------------------------------------------------------------ from data to cloud

def _kelvin(count: np.ndarray) -> np.ndarray:
    """GMGSI's infrared counts are the classic 8-bit satellite scale."""
    count = count.astype(np.float32)
    return np.where(count <= 176, 330.0 - count / 2.0, 418.0 - count)


def _sun_height(when: dt.datetime, width: int, height: int) -> np.ndarray:
    """Cosine of the sun's angle from overhead (1 = overhead, 0 = horizon)."""
    from .sun import subsolar_point
    sub_lat, sub_lon = subsolar_point(when)[:2]
    lat = np.radians(90.0 - (np.arange(height) + 0.5) * 180.0 / height)
    lon = np.radians(-180.0 + (np.arange(width) + 0.5) * 360.0 / width - sub_lon)
    s = math.radians(sub_lat)
    return (np.sin(lat)[:, None] * math.sin(s)
            + np.cos(lat)[:, None] * math.cos(s) * np.cos(lon)[None, :]
            ).astype(np.float32)


def _ramp(x, lo, hi):
    return np.clip((x - lo) / (hi - lo), 0.0, 1.0)


def _sunlit_gain(mu: np.ndarray) -> np.ndarray:
    """How bright the same surface appears at this sun height."""
    return np.maximum(mu, 0.02) ** 0.45


def _resize(a: np.ndarray, w: int, h: int, how=Image.BILINEAR) -> np.ndarray:
    return np.asarray(Image.fromarray(a.astype(np.float32), "F").resize((w, h), how))


def _blur(a: np.ndarray, step: int) -> np.ndarray:
    h, w = a.shape
    return _resize(_resize(a, w // step, h // step, Image.BOX), w, h, Image.BICUBIC)


def _land() -> np.ndarray:
    with Image.open(LAND_MASK_PATH) as im:
        im = im.convert("L").resize((HIST_W, HIST_H), Image.BILINEAR)
        return np.asarray(im).astype(np.float32) / 255.0


def _abs_lat(h: int) -> np.ndarray:
    return np.abs(90.0 - (np.arange(h, dtype=np.float32) + 0.5) * 180.0 / h)[:, None]


def _slots_around(when: dt.datetime) -> list[tuple[dt.datetime, float]]:
    before = when.replace(hour=when.hour - when.hour % SLOT_HOURS)
    part = (when - before).total_seconds() / (SLOT_HOURS * 3600)
    if part == 0:
        return [(before, 1.0)]
    return [(before, 1.0 - part),
            (before + dt.timedelta(hours=SLOT_HOURS), part)]


def _clear_ground(slots, land: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(temperature of the ground without cloud, how many degrees colder than
    that counts as cloud), both HIST_H x HIST_W."""
    clear = sum(w * _kelvin(_clear_sky("LW", s)) for s, w in slots)
    # The sea's temperature hardly changes over 100 km, so there the warmest
    # spot nearby is the better guess: it sees through cloud that sat over
    # one place all week.
    sea = np.where(land > 0.3, 0.0, clear)
    sea = np.asarray(Image.fromarray(sea.astype(np.float32), "F")
                     .resize((HIST_W // 4, HIST_H // 4), Image.NEAREST))
    sea = np.asarray(Image.fromarray(np.clip((sea - 200) * 2, 0, 255).astype(np.uint8))
                     .filter(ImageFilter.MaxFilter(7))
                     .filter(ImageFilter.GaussianBlur(3))).astype(np.float32) / 2 + 200
    sea = np.clip(_resize(sea, HIST_W, HIST_H), clear, clear + 12)
    clear = clear * land + sea * (1 - land)

    # How much colder than clear sky counts as cloud. The sea is steady, so a
    # few degrees will do; land cools and warms with the weather itself, the
    # more so the colder the climate.
    start_land = np.interp(clear, [235, 262, 285], [17, 13, 8])
    return clear, (start_land * land + 4.0 * (1 - land)).astype(np.float32)


def _infrared_cloud(lw: np.ndarray, slots, land: np.ndarray) -> np.ndarray:
    clear, start = _clear_ground(slots, land)
    clear = _resize(clear, OUT_W, OUT_H)
    start = _resize(start, OUT_W, OUT_H)
    span = np.interp(clear, [235, 262, 285], [26, 32, 42]).astype(np.float32)
    return _ramp(clear - _kelvin(lw), start, start + span) ** 0.7


# NOAA's mosaic: which satellite sees what (longitude above which it hangs,
# west border, east border; past 180 the count goes on).
_MOSAIC = ((-137.0, -178.2, -106.1), (-75.2, -106.1, -37.6), (0.0, -37.6, 22.75),
           (45.5, 22.75, 93.1), (140.7, 93.1, 181.8))


def _sea_glare(when: dt.datetime, width: int, height: int) -> np.ndarray:
    """Where a satellite sees the sun mirrored in the sea (0-1), halfway
    between itself and the point below the sun: bright, but no cloud."""
    from .sun import subsolar_point
    w, h = 720, 360
    lat = np.radians(90 - (np.arange(h) + 0.5) * 180 / h)[:, None]
    lon = -180 + (np.arange(w) + 0.5) * 360 / w
    normal = np.stack([np.cos(lat) * np.cos(np.radians(lon)),
                       np.cos(lat) * np.sin(np.radians(lon)),
                       np.broadcast_to(np.sin(lat), (h, w))])
    a, b = (math.radians(v) for v in subsolar_point(when)[:2])
    sun = np.array([math.cos(a) * math.cos(b), math.cos(a) * math.sin(b),
                    math.sin(a)])[:, None, None]
    out = np.zeros((h, w), np.float32)
    for sub, west, east in _MOSAIC:
        columns = np.where((lon - west + 1) % 360 < east - west + 2)[0]
        n, s = normal[:, :, columns], math.radians(sub)
        view = np.array([math.cos(s), math.sin(s), 0])[:, None, None] * 6.611 - n
        view /= np.sqrt((view ** 2).sum(0))
        half = sun + view  # a wave has to face this way to mirror the sun
        upright = (half * n).sum(0) / np.sqrt((half ** 2).sum(0))
        up = ((n * sun).sum(0) > 0.05) & ((n * view).sum(0) > 0.05)
        tilt = np.degrees(np.arccos(np.clip(upright, -1, 1)))
        out[:, columns] = np.maximum(out[:, columns],
                                     _ramp(27.0 - tilt, 0.0, 9.0) * up)
    return _resize(out, width, height)


def _visible_cloud(vis: np.ndarray, when: dt.datetime, slots,
                   land: np.ndarray) -> np.ndarray:
    # Each slot had its own sun, so compare brightness with the sun's height
    # taken out, and only trust a slot where the sun was up.
    total = np.zeros((HIST_H, HIST_W), np.float32)
    weight = np.zeros_like(total)
    for slot, share in slots:
        mu = _sun_height(slot, HIST_W, HIST_H)
        w = share * _ramp(mu, 0.08, 0.25) + 1e-6
        total += w * _clear_sky("VIS", slot).astype(np.float32) / _sunlit_gain(mu)
        weight += w
    clear = total / weight
    trust = _ramp(weight, 0.02, 0.2)
    # Open sea is dark. Outside the tropics (where the sun's glare is real)
    # anything brighter is cloud that never left all week.
    cap = 58.0 + 400.0 * _ramp(35.0 - _abs_lat(HIST_H), 0.0, 10.0)
    clear = np.where(land < 0.3, np.minimum(clear, cap), clear)

    mu = _sun_height(when, OUT_W, OUT_H)
    seen = vis.astype(np.float32) / _sunlit_gain(mu)
    clear = _resize(clear, OUT_W, OUT_H)
    cloud = _ramp((seen - clear) / np.maximum(215.0 - clear, 60.0), 0.10, 0.80) ** 0.85
    # Near sunrise/sunset, and in the far south and north where neighbouring
    # satellites disagree about brightness, leave it to the infrared.
    cloud *= _ramp(mu, 0.10, 0.30) * _resize(trust, OUT_W, OUT_H)
    cloud *= 1 - _sea_glare(when, OUT_W, OUT_H) * (1 - _resize(land, OUT_W, OUT_H))
    return cloud * _ramp(66.0 - _abs_lat(OUT_H), 0.0, 10.0)


def _shade(alpha: np.ndarray) -> Image.Image:
    """White cloud with greyer thin edges, for a bit of depth."""
    a = Image.fromarray((np.clip(alpha, 0, 1) * 250).astype(np.uint8))
    soft = a.filter(ImageFilter.GaussianBlur(2)).point(lambda p: 140 + p * 115 // 255)
    return Image.merge("RGBA", (soft, soft, soft, a))


def build(when: dt.datetime, timeout: float = 15.0) -> Image.Image:
    """The cloud layer for one published hour (see latest_time)."""
    slots = _slots_around(when)
    _ensure_history([s for s, _ in slots], timeout)
    lw = _download("LW", when, timeout)
    vis = _download("VIS", when, timeout)
    land = _land()
    ir = _infrared_cloud(lw, slots, land)
    light = _visible_cloud(vis, when, slots, land)
    layer = _shade(1.0 - (1.0 - ir) * (1.0 - 0.92 * light))
    if when.hour % SLOT_HOURS == 0:
        _save_history("LW", when, lw)
        _save_history("VIS", when, vis)
    _prune_history(when)
    return layer
