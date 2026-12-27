"""
"Real view": the Earth as satellites photographed it in the last half hour,
instead of a pre-rendered map with clouds painted over it.

Day side, five weather satellites that each look at one side of the Earth
all the time. All free and without a key:

  GOES-18, GOES-19   Pacific, Americas, Atlantic   NOAA, on Amazon
  Himawari-9         East Asia, Australia          NOAA, on Amazon
  GK-2A              India                         NOAA, on Amazon
  Meteosat (MTG)     Europe, Africa                EUMETSAT's map server

The first four publish what each pixel measured. Blue and green are used as
measured (GOES has no green: made from its neighbours). Red is measured by
GOES; the Asian satellites' red comes only in files bigger than all the
rest together, so there it is worked out from blue, green and one or two
small infrared bands (_MIX), which comes within 2-3 of 255 of the real one.
EUMETSAT gives away a finished colour picture, turned back into
measurements with a table (_MTG_TABLE).

Where none of them has light yet (just after sunrise, near the poles):
NASA's low-orbit VIIRS pictures. Near the poles today's; elsewhere the
ground as it looked without clouds in the last days, under the clouds that
the infrared picture shows now (cloudgen.py).

Night side: those high satellites are too far away to see city lights. The
lights are VIIRS's too, what was lit on most of the last nights, under the
infrared clouds of now.

Colours are not to taste: measured light, brought to the tones of NASA's
EPIC camera, which photographs the whole Earth at once from 1.5 million km
(_PHOTO).

Two pictures come out, kept in ~/.cache/earthwall/realview/:

  day.jpg     every place as if the sun stood right above it (linear light /
              DAY_RANGE, then gamma 2.2)
  night.jpg   every place at night

and, with the option "Finer detail when zoomed in", detail.jpg: like day.jpg
but up to 1 km per pixel, of only the area on the screen (_close_up).

render.py puts the real height of the sun back in for the moment it draws,
so the edge of the night is right at every redraw, not only when a new
picture comes in.

One build takes a minute or two and over a gigabyte of memory, so it runs
as its own low-priority process (`python -m earthwall.realview`), started
by the app: see tick().
"""
from __future__ import annotations

import datetime as dt
import io
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

MAP_ID = "real_view"
DIR = Path.home() / ".cache" / "earthwall" / "realview"
DAY_PATH = DIR / "day.jpg"
NIGHT_PATH = DIR / "night.jpg"
CLOSE_UP_PATH = DIR / "detail.jpg"
META_PATH = DIR / "meta.json"
ERROR_PATH = DIR / "error.txt"
BORDERS_PATH = DIR / "borders.npz"

W, H = 8192, 4096          # 5 km per pixel at the equator
DAY_RANGE = 1.25           # linear light that day.jpg's white stands for
GAMMA = 2.2
FEATHER = 5.0              # degrees of longitude either side of a border
LAT_EDGE = 76.0
FINEST = 111.3             # pixels per degree of the finest close-up: 1 km
_FINE_FROM = 64.0          # from here up, read the satellite's 1 km files
_UTC = dt.timezone.utc

# Measured reflectance (first row) -> light in a photo (second), for red,
# green and blue. From twelve NASA EPIC photos (six of 2026-12-23, six of
# October to December), all around the Earth, against satellite data of the
# same minutes: 1 to 99 % of the tones. The same for every satellite. See
# tools/real_view/NOTES.md.
_PHOTO = (
    ([.028, .035, .046, .070, .122, .218, .376, .524, .653, .757, 1.40],
     [.006, .013, .025, .053, .100, .185, .322, .488, .645, .765, 1.51]),
    ([.050, .067, .078, .100, .143, .235, .388, .543, .668, .771, 1.40],
     [.013, .030, .045, .070, .109, .190, .325, .500, .664, .793, 1.52]),
    ([.080, .109, .117, .133, .173, .259, .416, .571, .693, .807, 1.40],
     [.027, .059, .069, .087, .126, .202, .338, .508, .670, .790, 1.51]))

# EUMETSAT's picture (0-255) -> reflectance of the ground, haze taken out.
# Measured against GOES-19 where both see the Atlantic and Brazil.
_MTG_LEVELS = [0, 24, 40, 56, 72, 88, 104, 120, 136, 152, 168, 184, 200, 224, 255]
_MTG_TABLE = (
    [.012, .034, .048, .063, .088, .116, .162, .212, .263, .339, .439, .587, .726, .92, 1.15],
    [.012, .032, .045, .063, .084, .113, .157, .205, .257, .324, .423, .560, .703, .90, 1.13],
    [.020, .042, .050, .068, .093, .123, .168, .215, .266, .338, .432, .561, .688, .88, 1.10])

# name: (longitude for which its pictures are drawn, west border, east border,
# how much clear air scatters in each of the bands that are read). GOES-19
# itself hangs at -75.2; with that number its pictures land 20 km too far west.
SATELLITES = {
    "GOES-18": (-137.0, -178.2, -106.1, (0.184, 0.053, 0.016)),
    "GOES-19": (-75.0, -106.1, -37.6, (0.184, 0.053, 0.016)),
    "Meteosat": (0.0, -37.6, 62.0, ()),
    "GK-2A": (128.2, 62.0, 95.0, (0.184, 0.132, 0.001)),
    "Himawari-9": (140.7, 95.0, 181.8, (0.184, 0.132, 0.001, 0.0)),
}
_AIR = (0.053, 0.100, 0.184)  # the same for our red, green and blue

# Red and green out of the bands a, b, c... of a satellite, haze taken out:
# factors for 1, a, b, c, aa, ab, ac, bb, bc, cc. Fitted on two days of
# December 2026 against the measured red, and a green with some infrared in
# it, where plants are bright: these two see "green" closer to blue than the
# eye does.
_MIX = {
    "Himawari-9": (  # blue, green, 1.6 and 2.3 micron
        (-.0040, -.4163, 1.1956, -.0367, .4104, -2.6862, 7.0124, .3012, -2.7969,
         -4.0375, -.2995, 2.2964, -.0636, .3688, -.2023),
        (-.0019, .1641, .7374, .1770, -.0254, -1.2819, 3.5203, .1804, -.9050,
         -2.0861, -.2686, .6216, .4194, -1.3429, 1.2007)),
    "GK-2A": (  # blue, green, 1.6 micron
        (-.0127, -.4073, 1.2760, .2209, 4.0340, -9.2153, -1.4818, 5.5478,
         .8531, .2091),
        (-.0037, -.0721, .9579, .1840, 8.1597, -16.3154, -.5244, 8.3852,
         .2621, -.0147)),
}

_RED_SOIL = np.array([0.30, -0.35, -0.30], np.float32)

# Red of a cloud compared with the satellite's green, in the same data.
_WHITE_RED = {"Himawari-9": 0.984, "GK-2A": 1.041}


class _Grid:
    """The pixels of a picture that is worked out: the world, or a part."""

    def __init__(self, west=-180.0, north=90.0, per_degree=W / 360, w=W, h=H):
        self.west, self.north, self.per_degree = west, north, per_degree
        self.w, self.h = w, h
        self.lon = west + (np.arange(w) + 0.5) / per_degree
        self.lat = north - (np.arange(h) + 0.5) / per_degree
        self.around = w / per_degree > 359.9  # its left and right edge meet


_WORLD = _Grid()


class RealViewError(Exception):
    pass


def _ramp(x, lo: float, hi: float):
    """0 below lo, 1 above hi, smooth in between."""
    t = np.clip((x - lo) / (hi - lo), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


# ------------------------------------------------------------------ fetching

_session = None
_received = 0
_count_lock = threading.Lock()


def _http():
    global _session
    if _session is None:
        import requests
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry
        _session = requests.Session()
        _session.mount("https://", HTTPAdapter(
            pool_connections=8, pool_maxsize=16, max_retries=Retry(
                4, backoff_factor=0.5, status_forcelist=[500, 502, 503, 504])))
    return _session


def _fetch(url: str, timeout: float = 90, **kw) -> bytes:
    global _received
    resp = _http().get(url, timeout=timeout, **kw)
    resp.raise_for_status()
    with _count_lock:
        _received += len(resp.content)
    return resp.content


def _list(bucket: str, prefix: str) -> list[str]:
    text = _fetch(f"https://{bucket}.s3.amazonaws.com/", 20, params={
        "list-type": 2, "prefix": prefix}).decode()
    return re.findall(r"<Key>([^<]+)</Key>", text)


def _check_online() -> None:
    """Without internet the hundreds of downloads would each try again for a
    while: find out first."""
    import requests
    for url in ("https://noaa-goes19.s3.amazonaws.com/?max-keys=1",
                "https://gibs.earthdata.nasa.gov/", "https://view.eumetsat.int/"):
        try:
            requests.head(url, timeout=15)
            return
        except requests.RequestException as e:
            error = e
    raise RealViewError(f"no internet connection ({type(error).__name__})")


class _Remote(io.RawIOBase):
    """A big file on Amazon of which only the parts that are read, or named
    beforehand, get downloaded."""

    BLOCK = 1 << 19

    def __init__(self, bucket: str, key: str, before: "_Remote | None" = None):
        self.url = f"https://{bucket}.s3.amazonaws.com/{key}"
        if before is not None:  # opened before: what came in is still there
            self.size, self.pos, self.blocks = before.size, 0, before.blocks
            return
        head = _http().head(self.url, timeout=30)
        head.raise_for_status()
        self.size = int(head.headers["Content-Length"])
        self.pos = 0
        self.blocks: dict[int, bytes] = {}

    def readable(self):
        return True

    def seekable(self):
        return True

    def seek(self, offset, whence=0):
        self.pos = offset + (0, self.pos, self.size)[whence]
        return self.pos

    def tell(self):
        return self.pos

    def _load(self, first: int, last: int) -> None:
        data = _fetch(self.url, headers={"Range": "bytes={}-{}".format(
            first * self.BLOCK, min(self.size, (last + 1) * self.BLOCK) - 1)})
        for i in range(first, last + 1):
            at = (i - first) * self.BLOCK
            self.blocks[i] = data[at:at + self.BLOCK]

    def prefetch(self, ranges) -> None:
        """Download these (offset, length) parts, side by side."""
        want = sorted({i for at, n in ranges for i in range(
            at // self.BLOCK, (at + n - 1) // self.BLOCK + 1)} - set(self.blocks))
        runs: list[list[int]] = []
        for i in want:
            if runs and i == runs[-1][1] + 1 and i - runs[-1][0] < 16:
                runs[-1][1] = i
            else:
                runs.append([i, i])
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda run: self._load(*run), runs))

    def readinto(self, buffer):
        n = min(len(buffer), self.size - self.pos)
        if n <= 0:
            return 0
        first, last = self.pos // self.BLOCK, (self.pos + n - 1) // self.BLOCK
        for i in range(first, last + 1):
            if i not in self.blocks:
                self._load(i, i)
        data = b"".join(self.blocks[i] for i in range(first, last + 1))
        at = self.pos - first * self.BLOCK
        buffer[:n] = data[at:at + n]
        self.pos += n
        return n


def _read_needed(remote: _Remote, data, rows, cols, need):
    """(The part of the picture `data`, an HDF5 dataset, that the pixels
    `need` (at rows, cols) fall in, its first row, its first column). Only
    the chunks with such pixels are downloaded; the rest stays 0."""
    ch, cw = data.chunks
    where = np.unique((rows[need] // ch).astype(np.int64) * 100000
                      + (cols[need] // cw).astype(np.int64))
    chunks = [(int(v) // 100000 * ch, int(v) % 100000 * cw) for v in where]
    chunks = [(r, c) for r, c in chunks
              if 0 <= r < data.shape[0] and 0 <= c < data.shape[1]]
    parts = [data.id.get_chunk_info_by_coord(rc) for rc in chunks]
    remote.prefetch([(p.byte_offset, p.size) for p in parts
                     if p.byte_offset is not None])
    if not chunks:
        return np.zeros((ch, cw), data.dtype), 0, 0
    r0, c0 = min(r for r, _ in chunks), min(c for _, c in chunks)
    out = np.zeros((min(max(r for r, _ in chunks) + ch, data.shape[0]) - r0,
                    min(max(c for _, c in chunks) + cw, data.shape[1]) - c0),
                   data.dtype)
    for r, c in chunks:
        out[r - r0:r - r0 + ch, c - c0:c - c0 + cw] = data[r:r + ch, c:c + cw]
    return out, r0, c0


# ------------------------------------------------------------------ geometry

def _sun_vector(when: dt.datetime) -> tuple[float, float, float]:
    from .sun import subsolar_point
    lat, lon = (math.radians(v) for v in subsolar_point(when)[:2])
    return (math.cos(lat) * math.cos(lon), math.cos(lat) * math.sin(lon),
            math.sin(lat))


def _sun_height(when: dt.datetime, lat_deg, lon_deg) -> np.ndarray:
    """Sine of the sun's height above the horizon, on a lat x lon grid."""
    sx, sy, sz = _sun_vector(when)
    lat, lon = np.radians(lat_deg), np.radians(lon_deg)
    return (np.sin(lat)[:, None] * sz + np.cos(lat)[:, None]
            * (np.cos(lon) * sx + np.sin(lon) * sy)[None]).astype(np.float32)


class _Sector:
    """One satellite's part of a grid."""

    def __init__(self, name: str, grid: _Grid = _WORLD):
        self.name, self.grid = name, grid
        self.sub_lon, west, east, self.air = SATELLITES[name]
        first = math.ceil((west - FEATHER - grid.west) * grid.per_degree)
        last = math.floor((east + FEATHER - grid.west) * grid.per_degree)
        if not grid.around:
            first, last = max(0, first), max(0, min(grid.w, last))
        x = np.arange(first, last)
        self.lon = grid.west + (x + 0.5) / grid.per_degree
        self.cols = x % grid.w
        self.rows = np.where(np.abs(grid.lat) <= LAT_EDGE)[0]
        self.lat = grid.lat[self.rows]
        self.shape = (self.rows.size, x.size)
        lat, dlon = np.radians(self.lat), np.radians(self.lon - self.sub_lon)

        # Where each grid point is as the satellite sees it (GRS80, km).
        geoc = np.arctan(0.993305616 * np.tan(lat))
        r = 6356.7523 / np.sqrt(1 - 0.00669438 * np.cos(geoc) ** 2)
        flat = (r * np.cos(geoc)).astype(np.float32)[:, None]
        self.sx = 42164.16 - flat * np.cos(dlon).astype(np.float32)[None]
        self.sy = flat * np.sin(dlon).astype(np.float32)[None]
        self.sz = np.broadcast_to((r * np.sin(geoc)).astype(np.float32)[:, None],
                                  self.shape)

        cos_arc = (np.cos(lat)[:, None] * np.cos(dlon)[None]).astype(np.float32)
        zenith = np.arctan2(np.sqrt(np.maximum(0, 1 - cos_arc ** 2)),
                            cos_arc - 0.1513)
        self.mu_view = np.cos(zenith)
        side = np.minimum(_ramp(self.lon, west - FEATHER, west + FEATHER),
                          _ramp(-self.lon, -east - FEATHER, -east + FEATHER))
        self.weight = (side.astype(np.float32)[None]
                       * _ramp(82.0 - np.degrees(zenith), 0.0, 8.0)
                       * _ramp(LAT_EDGE - np.abs(self.lat), 0.0, 8.0
                               ).astype(np.float32)[:, None])

    def needed(self, when: dt.datetime) -> np.ndarray:
        """Pixels that will be used: this satellite's, and in daylight."""
        return (self.weight > 0) & (_sun_height(when, self.lat, self.lon) > 0)

    def angles(self) -> tuple[np.ndarray, np.ndarray]:
        """(east, south) of straight down, in radians, scanning the way
        Himawari and GK-2A do."""
        dist = np.sqrt(self.sx ** 2 + self.sy ** 2 + self.sz ** 2)
        return np.arctan2(self.sy, self.sx), np.arcsin(-self.sz / dist)


def _sample(data: np.ndarray, rows: np.ndarray, cols: np.ndarray) -> np.ndarray:
    ri = np.clip(np.rint(rows), 0, data.shape[0] - 1).astype(np.int32)
    ci = np.clip(np.rint(cols), 0, data.shape[1] - 1).astype(np.int32)
    return data[ri, ci]


# ---------------------------------------------------------------- satellites
# Each returns (reflectance per band, not finite where there is none, scan
# time).
# The agencies' reflectance still contains the sun's height: a white sheet
# measures 1 with the sun right above it and 0.5 with the sun at 30 degrees.

# The parts of GOES files that are already here, for when a close-up needs
# them again after the world picture.
_goes_files: dict[str, _Remote] = {}
_keep_goes = False

def _goes(sector: _Sector, when: dt.datetime):
    bucket = "noaa-goes" + sector.name[-2:]
    keys = []
    for back in (1, 0):
        t = when - dt.timedelta(hours=back)
        keys += _list(bucket, f"ABI-L2-MCMIPF/{t:%Y/%j/%H}/")

    def scan(key):
        return dt.datetime.strptime(re.search(r"_s(\d{11})", key).group(1),
                                    "%Y%j%H%M").replace(tzinfo=_UTC)

    keys = [k for k in keys if scan(k) <= when]
    if not keys:
        raise RealViewError(f"{sector.name}: no picture in the last hour")
    key = max(keys, key=scan)
    t = scan(key)
    need = sector.needed(t)
    if sector.grid.per_degree <= _FINE_FROM:  # all bands in one file, 2 km
        return _goes_bands(sector, need, bucket, [key] * 3,
                           [f"CMI_C0{n}" for n in (1, 2, 3)]), t
    fine = []
    for n in (1, 2, 3):  # 1 km; the red one 0.5 km
        same = [k for k in _list(
            bucket, f"ABI-L2-CMIPF/{t:%Y/%j/%H}/OR_ABI-L2-CMIPF-M6C0{n}_")
            if scan(k) == t]
        if not same:
            raise RealViewError(f"{sector.name}: no fine picture of {t:%H:%M}")
        fine.append(same[0])
    return _goes_bands(sector, need, bucket, fine, ["CMI"] * 3), t


def _goes_bands(sector: _Sector, need, bucket: str, keys, names) -> np.ndarray:
    import h5py

    dist = np.sqrt(sector.sx ** 2 + sector.sy ** 2 + sector.sz ** 2)
    east = np.arcsin(sector.sy / dist)
    north = np.arctan2(sector.sz, sector.sx)

    def band(key, name):
        remote = _Remote(bucket, key, _goes_files.get(key))
        if _keep_goes:
            _goes_files[key] = remote
        with h5py.File(io.BufferedReader(remote, 1 << 16), "r") as f:
            x0, dx, y0, dy = (float(f[v].attrs[a][0]) for v in ("x", "y")
                              for a in ("add_offset", "scale_factor"))
            cols, rows = np.rint((east - x0) / dx), np.rint((north - y0) / dy)
            data = f[name]
            scale, offset, blank = (data.attrs[a][0] for a in (
                "scale_factor", "add_offset", "_FillValue"))
            raw, r0, c0 = _read_needed(remote, data, rows, cols, need)
        rows, cols = rows - r0, cols - c0
        picture = raw.astype(np.float32) * np.float32(scale) + np.float32(offset)
        picture[raw == blank] = np.nan
        if dx < 20e-6:  # 0.5 km: averaged to 1 km, like the other two
            h, w = (n // 2 for n in picture.shape)
            picture = picture[:2 * h, :2 * w].reshape(h, 2, w, 2).mean((1, 3))
            rows, cols = (rows - 0.5) / 2, (cols - 0.5) / 2
        out = _sample(picture, rows, cols)
        out[~need] = np.nan
        return out

    return np.stack([band(k, n) for k, n in zip(keys, names)], 2)


def _slots(when: dt.datetime, first_minutes: int):
    """Ten-minute time slots, newest first, for an hour back."""
    for back in range(first_minutes, first_minutes + 70, 10):
        t = when - dt.timedelta(minutes=back)
        yield t.replace(minute=t.minute // 10 * 10, second=0, microsecond=0)


def _himawari(sector: _Sector, when: dt.datetime):
    import h5py

    bucket, full = "noaa-himawari9", 5500
    # (its name in the file name, pixels per 2 km)
    bands = {"blue": ("010-B11-M1C01", 2), "green": ("010-B11-M1C02", 2),
             "1.6": ("020-B11-M1C05", 1), "2.3": ("020-B11-M1C06", 1)}
    for t in _slots(when, 0):
        folder = f"AHI-L2-FLDK-ISatSS/{t:%Y/%m/%d/%H%M}/OR_HFD-"
        keys = {b: _list(bucket, folder + name + "-") for b, (name, _) in bands.items()}
        if all(len(k) == 88 for k in keys.values()):
            break
    else:
        raise RealViewError("Himawari-9: no picture in the last hour")

    need = sector.needed(t)
    east, south = sector.angles()
    step = 55.88799e-6  # radians per 2 km pixel
    rows = south / step + full / 2 - 0.5
    cols = east / step + full / 2 - 0.5
    # The full picture is 10 x 10 tiles without the 12 that see only space.
    layout = [(r, c) for r in range(10) for c in range(10)
              if not ((r in (0, 9) and c in (0, 1, 8, 9))
                      or (r in (1, 8) and c in (0, 9)))]
    wanted = set(np.unique((rows[need] // 550).astype(int) * 10
                           + (cols[need] // 550).astype(int)).tolist())

    def band(name):
        shrink = bands[name][1]
        picture = np.full((full, full), np.nan, np.float32)

        def tile(key):
            data = _fetch(f"https://{bucket}.s3.amazonaws.com/{key}")
            with h5py.File(io.BytesIO(data), "r") as f:
                raw = f["Sectorized_CMI"]
                r0 = int(f.attrs["tile_row_offset"][0]) // shrink
                c0 = int(f.attrs["tile_column_offset"][0]) // shrink
                value = raw[:].astype(np.float32)
                value[value < 0] = np.nan
                value *= np.float32(raw.attrs["scale_factor"][0])
            n = value.shape[0] // shrink
            picture[r0:r0 + n, c0:c0 + n] = value.reshape(
                n, shrink, n, shrink).mean((1, 3))

        chosen = []
        for key in keys[name]:
            r, c = layout[int(re.search(r"-T(\d+)_", key).group(1)) - 1]
            if r * 10 + c in wanted:
                chosen.append(key)
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(tile, chosen))
        out = _sample(picture, rows, cols)
        out[~need] = np.nan
        return out

    return np.stack([band(b) for b in bands], 2), t


def _gk2a(sector: _Sector, when: dt.datetime):
    import h5py

    bucket = "noaa-gk2a-pds"
    names = ("vi004_fd010ge", "vi005_fd010ge", "nr016_fd020ge")
    there: dict[str, list[str]] = {}
    for t in _slots(when, 0):
        folder = f"AMI/L1B/FD/{t:%Y%m/%d/%H}/gk2a_ami_le1b_"
        if folder not in there:
            there[folder] = [k for n in names for k in _list(bucket, folder + n)]
        keys = [k for k in there[folder] if f"_{t:%Y%m%d%H%M}" in k]
        if len(keys) == len(names):
            break
    else:
        raise RealViewError("GK-2A: no picture in the last hour")

    need = sector.needed(t)
    east, south = (np.degrees(v) for v in sector.angles())

    def band(key):
        remote = _Remote(bucket, key)
        with h5py.File(io.BufferedReader(remote, 1 << 16), "r") as f:
            data, a = f["image_pixel_values"], f.attrs
            scale = abs(float(a["cfac"][0])) / 65536
            rows = np.rint(float(a["loff"][0]) + south * scale - 1)
            cols = np.rint(float(a["coff"][0]) + east * scale - 1)
            part, r0, c0 = _read_needed(remote, data, rows, cols, need)
            picture = np.zeros(data.shape, data.dtype)
            picture[r0:r0 + part.shape[0], c0:c0 + part.shape[1]] = part
            shrink = data.shape[0] // 5500
            gain, offset, to_reflectance = (float(a[k][0]) for k in (
                "DN_to_Radiance_Gain", "DN_to_Radiance_Offset",
                "Radiance_to_Albedo_c"))
        # Top two bits: 2 = space, 3 = broken. Averaged down to 2 km.
        bad = (picture >> 15).astype(bool)
        n = 5500
        value = (picture & 0x3FFF).astype(np.float32)
        value[bad] = np.nan
        value = value.reshape(n, shrink, n, shrink).mean((1, 3))
        raw = _sample(value, (rows - (shrink - 1) / 2) / shrink,
                      (cols - (shrink - 1) / 2) / shrink)
        out = (raw * gain + offset) * to_reflectance
        out[~need] = np.nan
        return out

    return np.stack([band(k) for k in keys], 2), t


_EUMETSAT = "https://view.eumetsat.int/geoserver/ows"


def _eumetsat(layer: str, when: dt.datetime, west, south, east, north,
              width: int, height: int, tries: int = 4) -> np.ndarray:
    """A picture from EUMETSAT's map server, which is slow and breaks off
    now and then."""
    for attempt in range(tries):
        try:
            data = _fetch(_EUMETSAT, 120, params={
                "service": "WMS", "request": "GetMap", "version": "1.3.0",
                "layers": layer, "styles": "", "format": "image/png",
                "crs": "EPSG:4326", "bbox": f"{south},{west},{north},{east}",
                "width": width, "height": height,
                "time": f"{when:%Y-%m-%dT%H:%M:00Z}"})
            if not data.startswith(b"\x89PNG"):  # its complaints are XML
                said = re.sub(rb"<[^>]*>|\s+", b" ", data).decode("utf-8", "replace")
                raise RealViewError(" ".join(said.split())[:160])
            with Image.open(io.BytesIO(data)) as im:
                return np.asarray(im.convert("RGB"))
        except Exception as e:
            error = e
            if attempt + 1 < tries:
                time.sleep(2 + 3 * attempt)
    raise RealViewError(f"EUMETSAT: {type(error).__name__}: {error}")


def _mtg_picture(sector: _Sector, when: dt.datetime) -> tuple[np.ndarray, dt.datetime]:
    layer = "mtg_fd:rgb_truecolour"
    said = "only blank ones"
    for t in _slots(when, 10):
        try:
            probe = _eumetsat(layer, t, -20, -20, 20, 20, 32, 32, tries=2)
        except RealViewError as e:
            said = str(e)
            continue
        if probe.min() < 250 and probe.max() > 4:  # blank = not out yet
            break
    else:
        raise RealViewError(f"Meteosat: no picture in the last hour: {said}")
    h, w = sector.shape
    need = sector.needed(t)
    out = np.zeros((h, w, 3), np.uint8)
    step = 1 / sector.grid.per_degree
    west, north = sector.lon[0] - step / 2, sector.lat[0] + step / 2
    ys = np.linspace(0, h, 7).astype(int)
    xs = np.linspace(0, w, 5).astype(int)

    def tile(box):
        y0, y1, x0, x1 = box
        if not need[y0:y1, x0:x1].any():
            return
        small = _eumetsat(layer, t, west + x0 * step, north - y1 * step,
                          west + x1 * step, north - y0 * step, x1 - x0, y1 - y0)
        out[y0:y1, x0:x1] = small

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(tile, [(a, b, c, d) for a, b in zip(ys, ys[1:])
                             for c, d in zip(xs, xs[1:])]))
    return out, t


def _meteosat(sector: _Sector, when: dt.datetime):
    """Red, green, blue; with the sun's height and the air's haze already
    taken out."""
    kept = DIR / "meteosat.png"
    try:
        picture, t = _mtg_picture(sector, when)
        tmp = kept.with_suffix(".tmp")
        Image.fromarray(picture).save(tmp, "PNG", compress_level=1)
        os.replace(tmp, kept)
        os.utime(kept, (t.timestamp(), t.timestamp()))
    except Exception:
        # The one from last time, if it isn't too old: the sun's height is
        # out of it, so it still fits.
        try:
            t = dt.datetime.fromtimestamp(kept.stat().st_mtime, _UTC)
            if not dt.timedelta(0) <= when - t < dt.timedelta(hours=3):
                raise OSError("too old")
            with Image.open(kept) as im:
                picture = np.asarray(im)
            if picture.shape[:2] != sector.shape:
                raise OSError("other size")
        except OSError:
            picture = None
        if picture is None:
            raise
    out = np.empty(picture.shape, np.float32)
    for c in range(3):
        table = np.interp(np.arange(256), _MTG_LEVELS, _MTG_TABLE[c])
        out[..., c] = table.astype(np.float32)[picture[..., c]]
    blank = (picture.min(2) > 252) | (picture.max(2) < 3) | ~sector.needed(t)
    out[blank] = np.nan
    return out, t


# ------------------------------------------------------------------- the air

def _haze(air, mu_sun, mu_view, cos_between) -> np.ndarray:
    """Reflectance of clear air alone (sunlight scattered once)."""
    phase = 0.75 * (1 + cos_between ** 2)[..., None]
    ms, mv = mu_sun[..., None], mu_view[..., None]
    air = np.asarray(air, np.float32)
    return 1.15 * phase / (4 * (ms + mv)) * (1 - np.exp(-air * (1 / ms + 1 / mv)))


def _haze_from_above(air, mu_sun) -> np.ndarray:
    m = np.maximum(mu_sun, 0.08)
    return _haze(air, m, np.ones_like(m), -m)


def _between(sector: _Sector, when: dt.datetime) -> np.ndarray:
    """Cosine of the angle by which light turns on its way from the sun to
    the ground to the satellite (-1 = straight back)."""
    sun = _sun_vector(when)
    lat, lon = np.radians(sector.lat), np.radians(sector.lon)
    sub = math.radians(sector.sub_lon)
    view = (6.611 * math.cos(sub) - np.cos(lat)[:, None] * np.cos(lon)[None],
            6.611 * math.sin(sub) - np.cos(lat)[:, None] * np.sin(lon)[None],
            np.broadcast_to(-np.sin(lat)[:, None], sector.shape))
    length = np.sqrt(sum(v * v for v in view))
    return (-sum(s * v for s, v in zip(sun, view)) / length).astype(np.float32)


def _ground_light(refl: np.ndarray, sector: _Sector, mu, between):
    """What a camera right above each place would have measured with the sun
    right above it too and no air in between: the sun's height comes out,
    and the haze of looking (and being lit) at a slant."""
    # 1 / mu, but with less of it when the sun is very low: a cloud's side
    # is lit then, not its top (Li & Shibata 2006).
    up = 24.35 / (2 * mu + np.sqrt(498.5225 * mu * mu + 1))
    # Looking towards a low sun, clouds are dazzling (measured on four
    # satellites, 2026-12-25/26: up to 2-3 times as bright).
    dazzle = 1 + np.interp(mu, [0.12, 0.35, 0.55, 0.8], [1.6, 1.0, 0.7, 0.0]
                           ).astype(np.float32) * _ramp(between, 0.4, 0.95)
    out = refl * (np.where(mu > 0, up, 0) / dazzle)[..., None]
    slant = _haze(sector.air, np.maximum(mu, 0.08),
                  np.maximum(sector.mu_view, 0.12), between)
    # Clouds reach above much of the air. And with the sun very low the sum
    # above no longer holds: leave the haze in there.
    thick = 1.0 - 0.6 * np.clip(out[..., 1] / 0.8, 0, 1)
    low = 0.4 + 0.6 * _ramp(mu, 0.06, 0.30)
    return np.maximum(out - slant * (thick * low)[..., None], 0.0)


def _not_glint(ground: np.ndarray, sector: _Sector, mu, between,
               sea: np.ndarray, clouds: np.ndarray, wind: float | None = None):
    """(How much of the light (0-1) isn't the sun's reflection in the sea,
    the day's wind). A satellite sees that reflection halfway between itself
    and the point below the sun, hundreds of km wide; from right above, it
    isn't there. `wind`: as the world picture had it, for a close-up."""
    # How bright it should be with a middling wind (Cox & Munk 1954).
    half = np.sqrt(np.maximum((1 - between) / 2, 1e-4))
    m, v = np.maximum(mu, 0.05), np.maximum(sector.mu_view, 0.05)
    upright = np.minimum((m + v) / (2 * half), 1.0)
    spread = 0.003 + 0.00512 * 6.0
    shape = np.exp(-(1 / upright ** 2 - 1) / spread) / (math.pi * spread)
    mirror = 0.02 + 0.98 * (1 - half) ** 5
    glint = (math.pi * mirror * shape / (4 * m * v * upright ** 4)
             * _ramp(mu, 0.08, 0.25))
    glint[~(sea & (sector.weight > 0))] = 0

    # It is equally bright in all bands, so at most as bright as the darkest.
    excess = np.nan_to_num(np.maximum(ground.min(2) - 0.008, 0))
    if wind is None:
        core = glint > 0.06
        if core.sum() < 2000:
            return 1.0, 0.0
        # The day's wind: how bright the clearest quarter of it really is.
        wind = float(np.clip(np.percentile(excess[core] / glint[core], 25),
                             0.1, 1.5))
    glint *= wind
    ratio = excess / np.maximum(glint, 1e-4)
    # On calm water the mirror point itself is several times brighter.
    ratio /= 1 + 1.2 * _ramp(upright, math.cos(math.radians(5)),
                             math.cos(math.radians(2)))
    # Clearly brighter than that is cloud; or infrared is sure that it is.
    rest = np.maximum(excess * _ramp(ratio, 1.1, 2.4),
                      np.minimum(excess, 0.78 * clouds * _ramp(clouds, 0.3, 0.8))
                      * _ramp(ratio, 0.6, 1.3))
    return (1 - (1 - rest / np.maximum(excess, 1e-4)) * _ramp(glint, 0.008, 0.03),
            wind)


_CLEAR_SEA = np.array([0.007, 0.019, 0.032], np.float32)  # without haze


def _colours(ground: np.ndarray, name: str) -> np.ndarray:
    """Red, green and blue out of the bands of a satellite."""
    if name.startswith("GOES"):
        blue, red, near = (ground[..., i] for i in range(3))
        return np.stack([red, 0.45 * red + 0.45 * blue + 0.10 * near, blue], 2)
    if name == "Meteosat":
        return ground
    bands = [np.minimum(ground[..., i], 1.3) for i in range(ground.shape[2])]
    terms = [1.0, *bands] + [a * b for i, a in enumerate(bands) for b in bands[i:]]
    red, green = (np.clip(sum(np.float32(f) * x for f, x in zip(mix, terms)), 0, 1.4)
                  for mix in _MIX[name])
    # Cloud and snow are white, whatever they do in infrared.
    white = _ramp(bands[0], 0.25, 0.45)
    red += white * (bands[1] * _WHITE_RED[name] - red)
    out = np.stack([red, green, ground[..., 0]], 2)
    # Red soil is redder yet in photos (Australia, December 2026).
    warm = np.maximum(red - ground[..., 0], 0)[..., None]
    return np.maximum(out + warm * _RED_SOIL, 0.4 * out)


# ------------------------------------------------------- low-orbit satellites

_GIBS = "https://gibs.earthdata.nasa.gov/wms/epsg4326/best/wms.cgi"
_FILL_W, _FILL_H = W // 2, H // 2
_LIGHTS = "VIIRS_NOAA20_GapFilled_BRDF_Corrected_DayNightBand_Radiance"
_COLOUR = ("VIIRS_NOAA21_CorrectedReflectance_TrueColor",
           "VIIRS_NOAA20_CorrectedReflectance_TrueColor")
_KEEP_DAYS = 8


def _to_the_edge(picture: Image.Image) -> np.ndarray:
    """The server darkens the first column, at the date line, as if there
    were nothing beyond it: a thin dark line across Antarctica."""
    out = np.array(picture.convert("RGB"))
    out[:, 0] = out[:, 1]
    return out


def _gibs(layer: str, day: dt.date, keep: bool) -> np.ndarray | None:
    """A world picture of one day (rows, columns, RGB), or None if there is
    none. Days that are over stay on disk."""
    kind = "night" if layer == _LIGHTS else "day"
    path = DIR / "days" / f"{day:%Y%m%d}-{layer.split('_')[1]}-{kind}.jpg"
    if keep and path.exists():
        try:
            with Image.open(path) as im:
                return _to_the_edge(im)
        except OSError:
            pass
    data = _fetch(_GIBS, 200, params={
        "SERVICE": "WMS", "REQUEST": "GetMap", "VERSION": "1.3.0",
        "LAYERS": layer, "STYLES": "", "FORMAT": "image/png",
        "CRS": "EPSG:4326", "BBOX": "-90,-180,90,180",
        "WIDTH": _FILL_W, "HEIGHT": _FILL_H, "TIME": f"{day:%Y-%m-%d}"})
    with Image.open(io.BytesIO(data)) as im:
        im = im.convert("RGB")
    out = np.asarray(im)
    if (out.max(2) > 2).mean() < 0.01:
        return None
    if keep:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        im.save(tmp, "JPEG", quality=93)
        os.replace(tmp, path)
    return _to_the_edge(im)


def _tidy_days(today: dt.date) -> None:
    for path in (DIR / "days").glob("*.jpg"):
        try:
            day = dt.datetime.strptime(path.name[:8], "%Y%m%d").date()
            if (today - day).days > _KEEP_DAYS + 3:
                path.unlink()
        except (ValueError, OSError):
            pass


def _missing(picture: np.ndarray) -> np.ndarray:
    """No data: black, and the darkened pixels right beside it."""
    hole = Image.fromarray(((picture.max(2) < 6) * 255).astype(np.uint8))
    return np.asarray(hole.filter(ImageFilter.MaxFilter(13))) > 0


def _days_stack(layer_days) -> list[np.ndarray]:
    def one(args):
        try:
            return _gibs(*args, keep=True)
        except Exception:
            return None
    with ThreadPoolExecutor(3) as pool:
        return [p for p in pool.map(one, layer_days) if p is not None]


def _cached_daily(name: str, today: dt.date, make) -> np.ndarray:
    """A picture that is worked out once a day from the days before."""
    path = DIR / f"{name}.png"
    stamp = DIR / f"{name}.txt"
    try:
        if stamp.read_text() == f"{today}":
            with Image.open(path) as im:
                return np.asarray(im)
    except OSError:
        pass
    try:
        out = make()
    except Exception:
        if path.exists():  # yesterday's will do
            with Image.open(path) as im:
                return np.asarray(im)
        raise
    Image.fromarray(out).save(path, compress_level=3)
    stamp.write_text(f"{today}")
    return out


def _clear_ground(today: dt.date) -> np.ndarray:
    """The ground without clouds: per pixel the second darkest of the last
    days (the darkest is often a cloud's shadow)."""
    def make():
        days = [(layer, today - dt.timedelta(days=d))
                for d in range(1, _KEEP_DAYS + 1) for layer in _COLOUR]
        stack = _days_stack(days)
        if len(stack) < 4:
            raise RealViewError("NASA: too few days of VIIRS pictures")
        best = np.zeros((2, _FILL_H, _FILL_W, 3), np.uint8)
        level = np.full((2, _FILL_H, _FILL_W), 999, np.int16)
        for p in stack:
            v = p.astype(np.int16) @ np.array([2, 3, 1], np.int16) // 6
            v[_missing(p)] = 999
            first = v < level[0]
            second = ~first & (v < level[1])
            for m, to, frm in ((first, 1, 0),):
                best[to][m], level[to][m] = best[frm][m], level[frm][m]
            best[0][first], level[0][first] = p[first], v[first]
            best[1][second], level[1][second] = p[second], v[second]
        only_one = (level[1] == 999) & (level[0] < 999)
        best[1][only_one] = best[0][only_one]
        return best[1]
    return _cached_daily("ground", today, make)


def _city_lights(today: dt.date) -> np.ndarray:
    """What was lit on most of the last nights: northern lights, fires and
    lightning come and go, cities stay."""
    def make():
        stack = _days_stack([(_LIGHTS, today - dt.timedelta(days=d))
                             for d in range(1, _KEEP_DAYS + 1)])
        if not stack:
            raise RealViewError("NASA: no VIIRS night pictures")
        grey = np.sort(np.stack([p.max(2) for p in stack]), axis=0)
        return grey[len(stack) * 3 // 8]
    return _cached_daily("lights", today, make)


# VIIRS's pictures are brightened for the eye with this known curve.
_VIIRS_TABLE = (np.interp(np.arange(256), [0, 110, 160, 210, 240, 255],
                          [0, 30, 60, 120, 190, 255]) / 255 * 1.1).astype(np.float32)


# ------------------------------------------------------------ putting it together

def _resize(a: np.ndarray, size, how=Image.BILINEAR) -> np.ndarray:
    return np.asarray(Image.fromarray(a).resize(size, how))


def _clouds_now(cached: bool = False) -> np.ndarray:
    """How much cloud infrared sees, 0-1, on the output grid."""
    from . import clouds
    layer = clouds.get_cloud_layer(source="noaa", check_newer=True,
                                   cached_only=cached)
    if layer is None:
        return np.zeros((H, W), np.float32)
    alpha = layer.getchannel("A").resize((W, H), Image.BICUBIC)
    return np.asarray(alpha).astype(np.float32) / 250.0


_READERS = {"GOES-18": _goes, "GOES-19": _goes, "Himawari-9": _himawari,
            "GK-2A": _gk2a, "Meteosat": _meteosat}


def _sea() -> np.ndarray:
    path = Path(__file__).resolve().parent.parent / "assets" / "land_mask.png"
    with Image.open(path) as im:
        return np.asarray(im.convert("L").resize((W, H), Image.BILINEAR)) < 128


def _light(name: str, grid: _Grid, when: dt.datetime, clouds: np.ndarray,
           wet: np.ndarray, wind: float | None = None):
    """One satellite's part of a grid: (where it goes, light as if the sun
    were right above and there were no air, weight, time, wind)."""
    sector = _Sector(name, grid)
    refl, t = _READERS[name](sector, when)
    mu = _sun_height(t, sector.lat, sector.lon)
    between = _between(sector, t)
    where = np.ix_(sector.rows, sector.cols)
    if name != "Meteosat":
        refl = _ground_light(refl, sector, mu, between)
    keep, wind = _not_glint(refl, sector, mu, between, wet[where],
                            clouds[where], wind)
    refl = _colours(refl, name)
    if not isinstance(keep, float):
        refl = refl * keep[..., None] + _CLEAR_SEA * (1 - keep[..., None])
    # With the sun low, the haze sum above leaves clouds bluish or pinkish:
    # bring those back to white.
    grey = refl.mean(2, keepdims=True)
    tint = 1 - 0.85 * (_ramp(refl.min(2), 0.2, 0.4)
                       * (1 - _ramp(mu, 0.1, 0.45)))[..., None]
    refl = grey + (refl - grey) * tint
    good = np.isfinite(refl).all(2)
    # EUMETSAT's picture gets too dark before sunrise, then stops.
    dawn = (0.03, 0.14) if name == "Meteosat" else (0.0, 0.03)
    weight = np.where(good, sector.weight, 0) * _ramp(mu, *dawn)
    return where, np.nan_to_num(refl), weight.astype(np.float32), t, wind


# Two satellites see a mountain or a high cloud from opposite sides, so on the
# map they have it in two places, up to 30 km apart. Simply mixed over the
# whole width of a border, everything high would show twice. So only what is
# broad is mixed that wide (their colours differ a little); the details come
# from one satellite up to a line, from the other beyond it. The line goes
# where the two differ least.
_BROAD = 2.0       # degrees: what is wider than this gets mixed
_STEP = 8          # the broad part is kept with this many pixels as one
_LINE = 0.25       # degrees either side of the line
_ALIKE = 0.08, 0.22  # how far two satellites may differ for a line


def _wide(lon, border: float):
    """How much the satellite in the east counts there."""
    return _ramp(lon, border - FEATHER, border + FEATHER).astype(np.float32)


def _blur(a: np.ndarray, sigma: float) -> np.ndarray:
    n = math.ceil(3 * sigma)
    kernel = np.exp(-0.5 * (np.arange(-n, n + 1) / sigma) ** 2)
    kernel = (kernel / kernel.sum()).astype(np.float32)
    for axis in (0, 1):
        pad = [(n, n) if i == axis else (0, 0) for i in range(a.ndim)]
        full = np.pad(a, pad)
        a = sum(k * np.take(full, range(i, i + a.shape[axis]), axis)
                for i, k in enumerate(kernel))
    return a


def _find_line(border: float, lat, lon, west, east) -> dict:
    """What _one_eyed needs for one border. `west`, `east`: (light, weight
    without the border's) of the two satellites there."""
    both = np.minimum(west[1], east[1])
    h, w = (n // _STEP * _STEP for n in both.shape)

    def small(a):
        a = a[:h, :w]
        return a.reshape(h // _STEP, _STEP, w // _STEP, _STEP, *a.shape[2:]).mean((1, 3))

    seen = small((both > 0).astype(np.float32))
    sigma = _BROAD * W / 360 / _STEP
    share = np.maximum(_blur(seen, sigma), 1e-3)[..., None]
    parts = [small(light * (both > 0)[..., None]) for light, _ in (west, east)]
    broad = [_blur(part, sigma) / share for part in parts]
    # What is only seen from another side evens out within half a degree. If
    # something remains, they really disagree (one has the sun just rising,
    # say, and the sea grey): a line would show, so there it stays mixed.
    remains = _blur(parts[0] - parts[1] - (broad[0] - broad[1]) * seen[..., None], 1.2)
    dark = np.maximum(np.minimum(*parts).mean(2), 0)  # there the eye sees more
    alike = 1 - _ramp(np.abs(remains).max(2) / (0.05 + dark), *_ALIKE)
    alike = _blur(alike, 2.0) / _blur(np.ones_like(alike), 2.0)

    # The cheapest way from north to south, one column aside per row at most.
    near = np.abs(lon - border) < 0.7 * FEATHER
    differ = np.abs(np.sqrt(np.maximum(west[0], 0))
                    - np.sqrt(np.maximum(east[0], 0))).sum(2) * both
    cost = _blur(differ[:, near], 1.5) + 0.004 * np.abs(lon[near] - border) / FEATHER
    sums = cost.copy()
    for y in range(1, len(sums)):
        before = np.pad(sums[y - 1], 1, constant_values=np.inf)
        sums[y] += np.minimum(np.minimum(before[:-2], before[2:]) + 0.002, before[1:-1])
    line = np.empty(len(sums), int)
    line[-1] = sums[-1].argmin()
    for y in range(len(sums) - 2, -1, -1):
        a = max(0, line[y + 1] - 1)
        line[y] = a + sums[y, a:line[y + 1] + 2].argmin()
    return {"border": border, "lat": lat, "line": lon[near][line].astype(np.float32),
            "small_lat": lat[:h].reshape(-1, _STEP).mean(1),
            "small_lon": lon[:w].reshape(-1, _STEP).mean(1),
            "both": (small(both) * alike).astype(np.float32), "west": broad[0], "east": broad[1]}


def _one_eyed(line: dict, side: str, lat, lon, light, weight) -> np.ndarray:
    """What to add to light x weight of the satellite on that side, so that
    the details no longer get mixed over the whole border."""
    def there(a):  # the small picture `a`, at these places
        out = []
        for at, have in ((-lat, -line["small_lat"]), (lon, line["small_lon"])):
            x = np.clip(np.interp(at, have, np.arange(len(have))), 0, len(have) - 1)
            i = np.minimum(x.astype(int), len(have) - 2)
            out.append((i, (x - i).astype(np.float32)))
        (y, fy), (x, fx) = out
        a = a[y] * (1 - fy).reshape(-1, *[1] * (a.ndim - 1)) \
            + a[y + 1] * fy.reshape(-1, *[1] * (a.ndim - 1))
        fx = fx.reshape(1, -1, *[1] * (a.ndim - 2))
        return a[:, x] * (1 - fx) + a[:, x + 1] * fx

    middle = np.interp(-lat, -line["lat"], line["line"])[:, None]
    wide = _wide(lon, line["border"])[None]
    narrow = _ramp(lon[None], middle - _LINE, middle + _LINE).astype(np.float32)
    if side == "west":
        wide, narrow = 1 - wide, 1 - narrow
    alone = weight / np.maximum(wide, 1e-3)
    return ((light - there(line[side]))
            * ((narrow - wide) * np.minimum(alone, there(line["both"])))[..., None])


def _at_borders(name: str, lon: np.ndarray):
    """The borders of a satellite in these columns: (longitude, its side of
    it, its columns there, their longitudes, counted on past 180)."""
    for side, border in (("east", SATELLITES[name][1]), ("west", SATELLITES[name][2])):
        border = round((border + 180) % 360 - 180, 1)
        off = (lon - border + 180) % 360 - 180
        columns = np.where(np.abs(off) < FEATHER - 0.1)[0]
        if columns.size > 1:
            yield border, side, columns, border + off[columns]


def _sharpen_border(total, sides: dict, name: str, where, light, w) -> dict:
    """Called for one satellite after the other: once both of a border are
    in `total`, makes it _one_eyed. {border: its line}, for the close-up."""
    rows, cols = where[0][:, 0], where[1][0]
    lat, lines = _WORLD.lat[rows], {}
    for border, side, some, lon in _at_borders(name, _WORLD.lon[cols]):
        sides.setdefault(border, {})[side] = light[:, some], w[:, some], cols[some]
        if len(sides[border]) < 2:
            continue
        pair, wide = sides.pop(border), _wide(lon, border)
        lines[border] = line = _find_line(border, lat, lon, *(
            (pair[k][0], pair[k][1] / np.maximum(share, 1e-3))
            for k, share in (("west", 1 - wide), ("east", wide))))
        for k, (part, share, at) in pair.items():
            total[np.ix_(rows, at)] += _one_eyed(line, k, lat, lon, part, share)
    return lines


def _gather(when: dt.datetime, clouds: np.ndarray, wet: np.ndarray,
            log=lambda *a: None):
    """All satellites laid together: (sum of light x weight, weight,
    {satellite: its time or what went wrong}, {satellite: wind}, {border:
    its line, see _find_line})."""
    total = np.zeros((H, W, 3), np.float32)
    weight = np.zeros((H, W), np.float32)
    report: dict = {}
    winds: dict = {}
    sides: dict = {}  # what the first of two satellites has at their border
    lines: dict = {}
    # EUMETSAT is mostly waiting: beside the others, which go one by one to
    # keep memory low.
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(_light, "Meteosat", _WORLD, when, clouds, wet)
        for name in ("Himawari-9", "GK-2A", "GOES-19", "GOES-18", "Meteosat"):
            try:
                where, light, w, t, winds[name] = (
                    waiting.result() if name == "Meteosat"
                    else _light(name, _WORLD, when, clouds, wet))
                total[where] += light * w[..., None]
                weight[where] += w
                try:
                    lines.update(_sharpen_border(total, sides, name, where, light, w))
                except Exception as e:  # then that border is simply mixed
                    log("border of", name, f"{type(e).__name__}: {e}")
                report[name] = t
                log(name, f"{t:%H:%M}Z")
            except Exception as e:  # its area gets the low-orbit picture
                report[name] = f"{type(e).__name__}: {e}"[:300]
                log(name, report[name])
    return total, weight, report, winds, lines


def _past_the_edge(ground: np.ndarray, sea: np.ndarray) -> np.ndarray:
    """In winter VIIRS's day pictures stop at about 57 degrees, where the sun
    gets too low, with a poor last bit. Carry the land on from there as it
    looks just before the edge (snow, mostly), and the sea as sea."""
    out = ground.copy()
    h, w = ground.shape[:2]
    poor = round(1.5 * h / 180)
    for pic, water in ((out, sea), (out[::-1], sea[::-1])):  # north, south
        seen = pic[:h // 2].max(2) >= 6
        edge = np.where(seen.any(0), seen.argmax(0), 0)
        if np.median(edge) < h * 10 / 180:
            continue  # polar day: nothing stops here
        rows = np.arange(h // 2)[:, None]
        band = ((rows >= edge + poor) & (rows < edge + 3 * poor)
                & ~water[:h // 2])[..., None]
        total = (pic[:h // 2] * band).sum(0, dtype=np.float32)
        count = band.sum(0).astype(np.float32)
        # From some 15 degrees around, as much of it as is land.
        reach = round(15 * w / 360)
        window = np.bartlett(2 * reach + 3)[1:-1].astype(np.float32)
        around = lambda v: np.convolve(np.pad(v, reach, "wrap"), window, "valid")
        # Where there is hardly any land around: as elsewhere at that latitude.
        few = 0.05 * reach * poor
        usual = total.sum(0) / max(count.sum(), 1)
        land = ((np.stack([around(total[:, c]) for c in range(3)], 1) + few * usual)
                / (around(count[:, 0])[:, None] + few))
        last = int(edge.max()) + 2 * poor
        part, r = pic[:last].astype(np.float32), rows[:last]
        beyond = np.where(water[:last, :, None], np.float32([6, 16, 27]), land[None])
        mix = _ramp(edge + 2.0 * poor - r, 0.0, 1.0 * poor)[..., None]
        pic[:last] = part * (1 - mix) + beyond * mix
    return out


def _low_orbit(when: dt.datetime, clouds: np.ndarray, sea: np.ndarray) -> np.ndarray:
    """The world as reflectance (sun right above), for wherever the high
    satellites have nothing."""
    today = when.date()
    ground = _past_the_edge(_clear_ground(today), sea[::2, ::2])
    newest = np.zeros_like(ground)
    empty = np.ones(newest.shape[:2], bool)
    for layer, day, keep in ((_COLOUR[0], today, False), (_COLOUR[1], today, False),
                             (_COLOUR[0], today - dt.timedelta(days=1), True)):
        if not empty.any():
            break
        try:
            p = _gibs(layer, day, keep)
        except Exception:
            p = None
        if p is not None:
            use = empty & ~_missing(p)
            newest = np.where(use[..., None], p, newest)
            empty &= ~use
    newest = np.where(empty[..., None], ground, newest)
    # A sliver at the South Pole that no orbit covers: like its surroundings.
    for y in np.where(np.abs(90 - (np.arange(_FILL_H) + 0.5) * 180 / _FILL_H) > 80)[0]:
        row = newest[y].max(1)
        hole = row < 0.6 * np.median(row)
        if hole.any():
            newest[y, hole] = np.median(newest[y, ~hole], axis=0)

    out = np.empty((H, W, 3), np.float32)
    polar = _ramp(np.abs(_WORLD.lat), 60.0, 68.0).astype(np.float32)[:, None]
    for c in range(3):
        g = _VIIRS_TABLE[_resize(ground[..., c], (W, H), Image.BICUBIC)]
        n = _VIIRS_TABLE[_resize(newest[..., c], (W, H), Image.BICUBIC)]
        out[..., c] = (g * (1 - clouds) + 0.78 * clouds) * (1 - polar) + n * polar
    return out


def _encode(light: np.ndarray) -> np.ndarray:
    return (np.clip(light, 0, 1) ** (1 / GAMMA) * 255 + 0.5).astype(np.uint8)


def _wet(sea: np.ndarray) -> np.ndarray:
    """The sea and a little more: the reflection reaches over the outline of
    the coast."""
    return np.asarray(Image.fromarray(sea).convert("L")
                      .filter(ImageFilter.MaxFilter(5))) > 0


def _as_photo(light: np.ndarray, mu: np.ndarray) -> np.ndarray:
    """Pixels for day.jpg: the air back in, as seen from right above, and
    the tones of a photo."""
    thick = 1.0 - 0.6 * np.clip(light[..., 1:2] / 0.8, 0, 1)
    # (Deep in the night as if by day, for when the night is switched off.)
    light = light + _haze_from_above(
        _AIR, mu + _ramp(-mu, 0.2, 0.5) * (0.6 - mu)) * thick
    for c in range(3):
        light[..., c] = np.interp(light[..., c], *_PHOTO[c])
    return _encode(light / DAY_RANGE)


# ------------------------------------------------------------- the close-up
# Zoomed in far enough, the world picture's 5 km pixels show. For the area
# on the screen there can be a second, finer day picture, from the same
# satellite pictures as the world's: detail.jpg, with where it belongs in
# its comment. Only GOES for now: it covers the Americas, and its files let
# you read any part of them.

CLOSE_UP_SATELLITES = ("GOES-19", "GOES-18")
CLOSE_UP_EAST = SATELLITES["GOES-19"][2] + FEATHER
CLOSE_UP_FROM = 1.3 * W / 360   # pixels per degree: less zoom gains nothing
_CLOSE_UP_PIXELS = 20e6
RIM = 0.8                  # degrees over which it blends into the world


def _close_up(area, when: dt.datetime, day: np.ndarray, clouds: np.ndarray,
              wet: np.ndarray, report: dict, winds: dict, lines: dict,
              log=lambda *a: None):
    """(the picture or None, "ok" or why there is none). `area` is (west,
    south, east, north, pixels per degree); the rest is what the world
    picture was made with, and the world picture `day` itself."""
    global _keep_goes
    _keep_goes = True  # each strip needs some of what the one before did
    west, south, east, north, sharp = area
    wide, high = round((east - west) * sharp), round((north - south) * sharp)
    out = np.empty((high, wide, 3), np.uint8)
    k = W / 360
    any_fine = False
    said = "outside"
    rows = max(1, 4_000_000 // wide)  # in strips, for the memory
    for top in range(0, high, rows):
        grid = _Grid(west, north - top / sharp, sharp, wide, min(rows, high - top))
        box = ((west + 180) * k, (90 - grid.north) * k, (east + 180) * k,
               (90 - grid.north + grid.h / sharp) * k)

        def part(world, how=Image.BICUBIC):
            y0, y1 = max(0, int(box[1]) - 4), min(H, math.ceil(box[3]) + 4)
            x0, x1 = max(0, int(box[0]) - 4), min(W, math.ceil(box[2]) + 4)
            return np.asarray(Image.fromarray(world[y0:y1, x0:x1]).resize(
                (grid.w, grid.h), how,
                box=(box[0] - x0, box[1] - y0, box[2] - x0, box[3] - y0)))

        coarse = part(day)
        total = np.zeros((grid.h, grid.w, 3), np.float32)
        weight = np.zeros((grid.h, grid.w), np.float32)
        near = part(wet.astype(np.uint8) * 255, Image.BILINEAR) > 60
        cloud = np.clip(part(clouds), 0, 1)
        for name in CLOSE_UP_SATELLITES:
            t = report.get(name)
            sector = _Sector(name, grid)
            if not sector.shape[1] or not (sector.weight > 0).any():
                continue
            if not isinstance(t, dt.datetime):
                said = f"{name} is missing"
                continue
            if not sector.needed(t).any():
                said = "dark"
                continue
            where, light, w, _, _ = _light(name, grid, t, cloud, near,
                                           winds.get(name) or 0.0)
            total[where] += light * w[..., None]
            weight[where] += w
            down, across = where[0][:, 0], where[1][0]
            for border, side, some, lon in _at_borders(name, grid.lon[across]):
                if border in lines:
                    total[np.ix_(down, across[some])] += _one_eyed(
                        lines[border], side, grid.lat[down], lon,
                        light[:, some], w[:, some])
        del cloud, near
        if weight.max() < 0.5:
            out[top:top + grid.h] = coarse
            continue
        any_fine = True
        seen = total / np.maximum(weight, 1e-3)[..., None]
        fine = _as_photo(seen, _sun_height(when, grid.lat, grid.lon))
        w = np.clip(weight, 0, 1)[..., None]
        out[top:top + grid.h] = np.rint(fine * w + coarse * (1 - w)).astype(np.uint8)
        log(f"close-up: {min(100, 100 * (top + rows) // high)} %")
    return (Image.fromarray(out), "ok") if any_fine else (None, said)


def _save_close_up(picture: Image.Image, area) -> None:
    tmp = CLOSE_UP_PATH.with_suffix(".tmp")
    picture.save(tmp, "JPEG", quality=93, subsampling=0,
                 comment=json.dumps(list(area)))
    os.replace(tmp, CLOSE_UP_PATH)


def _only_close_up(area, log) -> None:
    """A close-up to go with the world picture that is already there."""
    meta = json.loads(META_PATH.read_text())
    report = {n: dt.datetime.fromtimestamp(t, _UTC)
              for n, t in meta["satellites"].items()}
    with Image.open(DAY_PATH) as im:
        day = np.asarray(im.convert("RGB"))
    picture, said = _close_up(
        area, dt.datetime.fromtimestamp(meta["started"], _UTC), day,
        _clouds_now(cached=True), _wet(_sea()), report, meta.get("winds", {}),
        _read_lines(meta["started"]), log)
    if json.loads(META_PATH.read_text())["started"] != meta["started"]:
        return  # a new world picture came in between
    if picture is None:
        CLOSE_UP_PATH.unlink(missing_ok=True)
    else:
        _save_close_up(picture, area)
    meta["close_up"] = {"area": list(area), "said": said}
    _write_meta(meta)


def _save_lines(lines: dict, started: float) -> None:
    tmp = BORDERS_PATH.with_suffix(".tmp.npz")
    np.savez(tmp, started=started, **{f"{border}/{k}": v
                                      for border, line in lines.items()
                                      for k, v in line.items()})
    os.replace(tmp, BORDERS_PATH)


def _read_lines(started: float) -> dict:
    lines: dict = {}
    try:
        with np.load(BORDERS_PATH) as f:
            if float(f["started"]) == started:
                for name in f.files:
                    border, _, k = name.partition("/")
                    if k:
                        lines.setdefault(float(border), {})[k] = f[name]
    except (OSError, ValueError, KeyError):
        pass  # then the borders are simply mixed
    return lines


def _write_meta(meta: dict) -> None:
    tmp = META_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, indent=1))
    os.replace(tmp, META_PATH)


def build(when: dt.datetime | None = None, log=lambda *a: None, area=None):
    """(day picture, night picture, report, extra). See the top of this
    file. `extra` has the winds and, with an `area`, its close-up."""
    global _keep_goes
    when = when or dt.datetime.now(_UTC)
    DIR.mkdir(parents=True, exist_ok=True)
    clouds = np.clip(_clouds_now(), 0, 1)
    log("infrared clouds")
    sea = _sea()
    fill = _low_orbit(when, clouds, sea)
    log("low-orbit pictures")
    wet = _wet(sea)
    _keep_goes = area is not None and area[4] <= _FINE_FROM
    total, weight, report, winds, lines = _gather(when, clouds, wet, log)
    if not any(isinstance(t, dt.datetime) for t in report.values()):
        raise RealViewError(f"no satellite could be read: {report}")

    mu = _sun_height(when, _WORLD.lat, _WORLD.lon)
    day = np.empty((H, W, 3), np.uint8)
    for lo in range(0, H, 256):
        s = slice(lo, lo + 256)
        w = np.clip(weight[s], 0, 1)[..., None]
        seen = total[s] / np.maximum(weight[s], 1e-3)[..., None]
        day[s] = _as_photo(seen * w + fill[s] * (1 - w), mu[s])
    del total, weight, fill, mu

    extra = {"winds": winds, "lines": lines}
    if area is not None:
        try:
            extra["close_up"] = _close_up(area, when, day, clouds, wet,
                                          report, winds, lines, log)
        except Exception as e:  # then the world picture has to do
            extra["close_up"] = None, f"{type(e).__name__}: {e}"[:300]
            log("close-up:", extra["close_up"][1])
        _goes_files.clear()

    lights = _resize(_city_lights(when.date()), (W, H), Image.BICUBIC)
    glow = np.clip(lights.astype(np.float32) / 255 - 0.25, 0, 1) ** 2 * 1.2
    glow *= 1 - 0.85 * clouds  # light still gets through thin cloud
    night = np.empty((H, W, 3), np.uint8)
    for c, (warm, dark) in enumerate(zip((1.0, 0.82, 0.55),
                                         (0.0008, 0.0012, 0.0025))):
        night[..., c] = _encode(glow * warm + 0.012 * clouds + dark)
    _tidy_days(when.date())
    return Image.fromarray(day), Image.fromarray(night), report, extra


def main() -> int:
    began, cpu = time.time(), time.process_time()
    if hasattr(os, "nice"):  # Windows: set by _start()
        os.nice(10)
    if sys.stdout is None:  # pythonw
        sys.stdout = sys.stderr = open(os.devnull, "w")

    def log(*a):
        print(f"{time.time() - began:6.1f} s  {_received / 1e6:6.0f} MB ", *a, flush=True)

    args = sys.argv[1:]
    area = tuple(float(v) for v in args[0].split(",")) if args else None
    try:
        _check_online()
        if "only" in args[1:]:
            _only_close_up(area, log)
            log("done, cpu", round(time.process_time() - cpu, 1), "s")
            return 0
        day, night, report, extra = build(log=log, area=area)
        for path, im in ((DAY_PATH, day), (NIGHT_PATH, night)):
            im.save(path.with_suffix(".tmp"), "JPEG", quality=93, subsampling=0)
        os.replace(NIGHT_PATH.with_suffix(".tmp"), NIGHT_PATH)
        os.replace(DAY_PATH.with_suffix(".tmp"), DAY_PATH)
        picture, said = extra.get("close_up", (None, ""))
        if picture is not None:
            _save_close_up(picture, area)
        else:
            CLOSE_UP_PATH.unlink(missing_ok=True)
        _save_lines(extra["lines"], began)
        times = {n: t.timestamp() for n, t in report.items()
                 if isinstance(t, dt.datetime)}
        problems = {n: t for n, t in report.items() if isinstance(t, str)}
        _write_meta({
            "started": began, "satellites": times, "problems": problems,
            "winds": extra["winds"],
            "close_up": {"area": list(area), "said": said} if area else None,
            "seconds": round(time.time() - began, 1),
            "cpu_seconds": round(time.process_time() - cpu, 1),
            "megabytes": round(_received / 1e6)})
        log("done, cpu", round(time.process_time() - cpu, 1), "s")
        return 0
    except Exception as e:
        DIR.mkdir(parents=True, exist_ok=True)
        ERROR_PATH.write_text(
            f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {type(e).__name__}: {e}\n")
        log("failed:", type(e).__name__, e)
        return 1


# ------------------------------------------------------------- in the app
# Everything below runs in the app itself: starting builds and telling how
# old the pictures are.

_TIMEOUT = 20 * 60
_RETRY = 10 * 60
_process: subprocess.Popen | None = None
_process_started = 0.0
_retry_at = 0.0
_last_used: float | None = None
# remote.py answers other devices now; when one of them last wanted a view.
serving = False
_asked = 0.0
_ASKED_LATELY = 3600
_info: tuple[int, dict] | None = None
# What the last wallpaper showed, and the one before: see note_area().
_areas: list[tuple] = []
_areas_before: list[tuple] = []


def ready() -> bool:
    return DAY_PATH.exists() and NIGHT_PATH.exists()


def drawn_with(settings: dict) -> bool:
    """Whether renders show Real view now (chosen, and there is a picture)."""
    return settings.get("map_set") == MAP_ID and ready()


def note_used() -> None:
    """A render showed it. Without renders (screen off, paused, a game in
    front) no new pictures are fetched."""
    global _last_used
    _last_used = time.time()


def note_asked() -> None:
    """Another device wants a view (remote.py)."""
    global _asked
    _asked = time.time()


def _for_remote(last: dict | None) -> bool:
    """Whether other devices need new pictures, whatever this screen shows:
    one asked in the last hour, or they are an hour old. Without that the
    first view in the morning would be last night's."""
    now = time.time()
    return serving and (last is None or now - _asked < _ASKED_LATELY
                        or now - last.get("started", 0) > _ASKED_LATELY)


def note_area(when, west: float, south: float, east: float, north: float,
              per_degree: float) -> None:
    """A wallpaper (not a preview) of the moment `when` showed this part of
    the world, this big: several times for one with several monitors."""
    global _areas, _areas_before
    if not _areas or _areas[0][0] != when:
        _areas_before, _areas = _areas, []
    _areas.append((when, west, south, east, north, per_degree))


def _in_reach(west: float, east: float) -> tuple[float, float]:
    """The part of these longitudes that close-ups exist for (none if the
    second isn't larger than the first)."""
    return max(((max(-180.0, west + turn), min(CLOSE_UP_EAST, east + turn))
                for turn in (-360, 0, 360)), key=lambda p: p[1] - p[0])


def _area_shown(settings: dict):
    """((west, south, east, north, pixels per degree) of the most zoomed
    view on the wallpaper, None) or (None, why it needs no close-up)."""
    if not _areas:
        return None, ""
    zoomed = [a for a in _areas if a[5] >= CLOSE_UP_FROM]
    if not zoomed:
        return None, "far"
    best = None
    for _, west, south, east, north, sharp in zoomed:
        west, east = _in_reach(west, east)
        south, north = max(south, -LAT_EDGE), min(north, LAT_EDGE)
        if (east - west > 1 and north - south > 1
                and (best is None or sharp > best[4])):
            best = (west, south, east, north, sharp)
    return (best, None) if best else (None, "outside")


def _area_to_build(shown, settings: dict) -> tuple:
    """That view with something around it, and more on the side it moves to
    (a view that follows the sun, say)."""
    west, south, east, north, sharp = shown
    moved = 0.0
    if len(_areas) == len(_areas_before) == 1:
        (t1, w1, _, e1, _, p1), (t0, w0, _, e0, _, p0) = _areas[0], _areas_before[0]
        minutes = (t1 - t0).total_seconds() / 60
        shift = ((w1 + e1 - w0 - e0) / 2 + 180) % 360 - 180
        if p1 == p0 and minutes > 1 and abs(shift) < 2 * minutes:
            moved = shift / minutes * (
                max(10, int(settings.get("real_view_minutes", 30))) + 10)
            moved = max(-20.0, min(20.0, moved))
    room = RIM + 0.1
    west, east = _in_reach(
        math.floor(2 * (west - room + min(moved, 0))) / 2,
        math.ceil(2 * (east + room + max(moved, 0))) / 2)
    south = max(-LAT_EDGE, math.floor(2 * (south - room)) / 2)
    north = min(LAT_EDGE, math.ceil(2 * (north + room)) / 2)
    sharp = min(FINEST, sharp,
                math.sqrt(_CLOSE_UP_PIXELS / ((east - west) * (north - south))))
    return west, south, east, north, round(sharp, 2)


def _covers(area, shown) -> bool:
    """Whether a close-up of `area` is good enough for a view."""
    west, south, east, north, sharp = shown
    return (area[0] - 0.1 <= west and area[2] + 0.1 >= east
            and area[1] - 0.1 <= south and area[3] + 0.1 >= north
            and (area[4] > 0.75 * min(sharp, FINEST)
                 # as fine as it gets for so large an area
                 or area[4] ** 2 * (area[2] - area[0]) * (area[3] - area[1])
                 > 0.9 * _CLOSE_UP_PIXELS))


def close_up(west: float, south: float, east: float, north: float):
    """(picture, its _Grid) if there is a close-up for some of this area, for
    a render."""
    try:
        with Image.open(CLOSE_UP_PATH) as im:
            a = json.loads(im.info["comment"])
            w, e = max(((west + turn, east + turn) for turn in (-360, 0, 360)),
                       key=lambda p: min(p[1], a[2]) - max(p[0], a[0]))
            if w >= a[2] or e <= a[0] or south >= a[3] or north <= a[1]:
                return None
            return im.convert("RGB"), _Grid(a[0], a[3], a[4], *im.size)
    except (OSError, ValueError, KeyError, IndexError):
        return None


def info() -> dict | None:
    """What the last build wrote about itself (META_PATH)."""
    global _info
    try:
        stamp = META_PATH.stat().st_mtime_ns
        if _info is None or _info[0] != stamp:
            _info = (stamp, json.loads(META_PATH.read_text()))
        return _info[1]
    except (OSError, ValueError):
        return None


def tick(settings: dict) -> None:
    """Called every now and then: starts a build when one is due. Never
    waits for it."""
    global _process, _retry_at
    chosen = settings.get("map_set") == MAP_ID
    if not chosen and not serving:
        stop()
        return
    now = time.time()
    if _process is not None:
        code = _process.poll()
        if code is None:
            if now - _process_started > _TIMEOUT:
                stop()
                _retry_at = now + _RETRY
            return
        _process = None
        if code != 0:
            _retry_at = now + _RETRY
    last = info() if ready() else None
    every = max(10, int(settings.get("real_view_minutes", 30))) * 60
    shown = (_area_shown(settings)[0]
             if chosen and settings.get("real_view_detail") else None)
    if now < _retry_at:
        return
    if last and 0 <= now - last.get("started", 0) < every:
        # Not time for new pictures; but zoomed in on something else, its
        # close-up can be made to go with the world picture there is.
        if (shown and "winds" in last and not _covers(
                (last.get("close_up") or {}).get("area") or (0, 0, 0, 0, 0), shown)):
            _start(_area_to_build(shown, settings), only=True)
        return
    if not _for_remote(last):
        unused = max(900, 2.5 * float(settings.get("interval_seconds", 300)))
        if not chosen or (last and _last_used is not None
                          and now - _last_used > unused):
            return
    _start(_area_to_build(shown, settings) if shown else None)


def _start(area=None, only: bool = False) -> None:
    global _process, _process_started
    args = [",".join(str(v) for v in area)] if area else []
    flags = 0
    if sys.platform == "win32":
        flags = (subprocess.CREATE_NO_WINDOW
                 | subprocess.BELOW_NORMAL_PRIORITY_CLASS)
    _process_started = time.time()
    _process = subprocess.Popen(
        [sys.executable, "-m", "earthwall.realview", *args,
         *(["only"] if only else [])],
        cwd=Path(__file__).resolve().parent.parent, creationflags=flags,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)


def stop() -> None:
    """End a build that is running (another map chosen, app closing)."""
    global _process
    if _process is not None and _process.poll() is None:
        _process.terminate()
    _process = None


def status_text() -> str:
    """One line for the window."""
    building = _process is not None and _process.poll() is None
    last = info() if ready() else None
    if last is None:
        if building:
            return ("Getting the first satellite pictures, which takes a few "
                    "minutes. Until then you see a normal map.")
        return ("No satellite pictures yet. Until there are, you see a "
                "normal map.")
    now = time.time()
    ages = sorted((now - t) / 60 for t in last["satellites"].values())
    if ages[-1] < 180:
        text = f"Taken {ages[0]:.0f}-{ages[-1]:.0f} minutes ago."
    else:
        text = f"Taken {ages[-1] / 60:.0f} hours ago."
    if building:
        text += " Getting new ones now."
    if last.get("problems"):
        text += " Missing this time: " + ", ".join(last["problems"]) + "."
    return text


def close_up_text(settings: dict) -> str:
    """One line for the window about the finer picture."""
    if not settings.get("real_view_detail"):
        return ""
    shown, why = _area_shown(settings)
    if shown is None:
        return {"far": "Starts when you zoom in further.",
                "outside": "Only for the Americas, for now."}.get(why, "")
    last = (info() or {}).get("close_up") or {}
    if _covers(last.get("area") or (0, 0, 0, 0, 0), shown):
        if last["said"] == "ok":
            km = max(1.0, FINEST / last["area"][4])
            return f"On: {km:.1f} km per pixel instead of 5."
        if last["said"] == "dark":
            return "It is night there now."
    if _process is not None and _process.poll() is None:
        return "Getting it now."
    return "Comes with the next pictures."


if __name__ == "__main__":
    sys.exit(main())
