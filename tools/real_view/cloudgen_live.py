"""
The cloud layer straight from the five weather satellites, instead of from
NOAA's hourly mosaic of them (cloudgen.py): infrared at 2-3 km instead of
8 km, and minutes instead of an hour or more old.

  GOES-18, GOES-19   Americas, Pacific, Atlantic. NOAA, on Amazon, no key.
                     Infrared (band 13), cloud phase and optical depth.
  Himawari-9         East Asia, Australia. Same place. Infrared (band 13),
                     and by day near-infrared (band 5) for low sea cloud.
  Meteosat 0 / 45E   Europe, Africa, Indian Ocean. EUMETSAT's public map
                     server: infrared and cloud mask, as finished pictures.
                     Slow (minutes), all of it waiting.

"Cloud phase" and "cloud mask" are the agencies' own verdict, cloud or not,
for every pixel, day and night. Where there is one it decides, and infrared
only says how thick the cloud looks. Himawari's is a 340 MB file, so there
infrared is compared with the clear-sky history of cloudgen.py instead.

Each satellite is laid over the hourly layer in its own part of the world,
fading out towards its neighbours and towards the edge of its view. A
satellite that can't be fetched simply leaves the hourly layer showing.

The layer is OUT_W wide (5 km per pixel at the equator): the bundled maps
have 3.7 km, and the full 2 km would take 800 MB of memory. One update is
~120 MB of downloads.
"""
from __future__ import annotations

import bz2
import datetime as dt
import math
import re
import struct
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import numpy as np
import requests
from PIL import Image, ImageFilter

from earthwall import cloudgen
from earthwall.cloudgen import CloudSourceError, _ramp

OUT_W, OUT_H = 8192, 4096
LAT_EDGE = 72.0
FEATHER = 5.0  # degrees of longitude either side of a border
_UTC = dt.timezone.utc
_EUMETSAT_WMS = "https://view.eumetsat.int/geoserver/ows"

_LAT = 90.0 - (np.arange(OUT_H) + 0.5) * 180.0 / OUT_H
_ROWS = np.where(np.abs(_LAT) <= LAT_EDGE)[0]

# name: (longitude above which it hangs, west border, east border). Borders
# are halfway between neighbours; past 180 the count goes on.
SATELLITES = {
    "GOES-18": (-137.0, -178.2, -106.1),
    "GOES-19": (-75.2, -106.1, -37.6),
    "Meteosat 0": (0.0, -37.6, 22.75),
    "Meteosat 45E": (45.5, 22.75, 93.1),
    "Himawari-9": (140.7, 93.1, 181.8),
}


# ------------------------------------------------------------------ geometry

class _Sector:
    """One satellite's part of the output grid."""

    def __init__(self, sub_lon: float, west: float, east: float):
        self.sub_lon = sub_lon
        per_deg = OUT_W / 360.0
        self.x = np.arange(math.ceil((west - FEATHER + 180) * per_deg),
                           math.floor((east + FEATHER + 180) * per_deg))
        self.lon = -180.0 + (self.x + 0.5) / per_deg
        self.cols = self.x % OUT_W
        self.shape = (_ROWS.size, self.x.size)
        lat, dlon = np.radians(_LAT[_ROWS]), np.radians(self.lon - sub_lon)

        # The satellite's view of each grid point (GRS80 earth, km).
        geoc = np.arctan(0.993305616 * np.tan(lat))
        r = 6356.7523 / np.sqrt(1 - 0.00669438 * np.cos(geoc) ** 2)
        flat = (r * np.cos(geoc)).astype(np.float32)[:, None]
        self.sx = 42164.16 - flat * np.cos(dlon).astype(np.float32)[None]
        self.sy = flat * np.sin(dlon).astype(np.float32)[None]
        self.sz = (r * np.sin(geoc)).astype(np.float32)[:, None]

        cos_arc = (np.cos(lat)[:, None] * np.cos(dlon)[None]).astype(np.float32)
        self.zenith = np.degrees(np.arctan2(
            np.sqrt(np.maximum(0, 1 - cos_arc ** 2)), cos_arc - 0.1513))
        side = np.minimum(_ramp(self.lon, west - FEATHER, west + FEATHER),
                          _ramp(-self.lon, -east - FEATHER, -east + FEATHER))
        self.weight = (side.astype(np.float32)[None]
                       * _ramp(80.0 - self.zenith, 0.0, 6.0)
                       * _ramp(LAT_EDGE - np.abs(_LAT[_ROWS]), 0.0, 4.0
                               ).astype(np.float32)[:, None])

    def cut(self, grid: np.ndarray) -> np.ndarray:
        """This sector's part of a world-wide grid of any size."""
        h, w = grid.shape
        big = np.asarray(Image.fromarray(grid.astype(np.float32), "F").resize(
            (OUT_W, OUT_H), Image.BILINEAR)) if (w, h) != (OUT_W, OUT_H) else grid
        return big[_ROWS][:, self.cols]


# ------------------------------------------------------------------ fetching

def _list(bucket: str, prefix: str) -> list[str]:
    resp = requests.get(f"https://{bucket}.s3.amazonaws.com/", timeout=15,
                        params={"list-type": 2, "prefix": prefix})
    resp.raise_for_status()
    return re.findall(r"<Key>([^<]+)</Key>", resp.text)


def _get(bucket: str, key: str) -> bytes:
    resp = requests.get(f"https://{bucket}.s3.amazonaws.com/{key}", timeout=90)
    resp.raise_for_status()
    return resp.content


def _sample(data: np.ndarray, rows: np.ndarray, cols: np.ndarray) -> np.ndarray:
    ri = np.clip(np.rint(rows), 0, data.shape[0] - 1).astype(np.int32)
    ci = np.clip(np.rint(cols), 0, data.shape[1] - 1).astype(np.int32)
    return data[ri, ci]


def _goes(bucket: str, sector: _Sector):
    """(temperature K, cloud 0/1 or None, optical depth or None, scan time)"""
    import h5py

    now = dt.datetime.now(_UTC)
    hours = [now - dt.timedelta(hours=h) for h in (1, 0)]

    def keys(product, extra=""):
        return [k for h in hours for k in _list(
            bucket, f"ABI-L2-{product}/{h:%Y/%j/%H}/OR_ABI-L2-{product}-M6{extra}_")]

    ir_keys, phase_keys = keys("CMIPF", "C13"), keys("ACTPF")
    if not ir_keys:
        raise CloudSourceError(f"{bucket}: no pictures in the last hour")

    def scan(key):
        return re.search(r"_s(\d{11})", key).group(1)

    # The newest scan whose cloud phase is out too (a minute later), unless
    # that has fallen behind.
    phases = {scan(k): k for k in phase_keys}
    key = next((k for k in reversed(ir_keys[-3:]) if scan(k) in phases), ir_keys[-1])
    depth_key = next((k for k in reversed(keys("CODF")) if scan(k) <= scan(key)), None)

    with h5py.File(BytesIO(_get(bucket, key)), "r") as f:
        cmi = f["CMI"]
        raw = cmi[:]
        fill = cmi.attrs["_FillValue"][0]
        scale, offset = (float(cmi.attrs[a][0]) for a in ("scale_factor", "add_offset"))
        x0, dx, y0, dy = (float(f[v].attrs[a][0]) for v in ("x", "y")
                          for a in ("add_offset", "scale_factor"))
    s = sector
    cols = (np.arcsin(s.sy / np.sqrt(s.sx**2 + s.sy**2 + s.sz**2)) - x0) / dx
    rows = (np.arctan2(np.broadcast_to(s.sz, s.sx.shape), s.sx) - y0) / dy
    v = _sample(raw, rows, cols)
    temp = v.astype(np.float32) * scale + offset
    temp[v == fill] = np.nan

    mask = depth = None
    if scan(key) in phases:
        with h5py.File(BytesIO(_get(bucket, phases[scan(key)])), "r") as f:
            phase = _sample(f["Phase"][:], rows, cols)
        mask = ((phase >= 1) & (phase <= 5)).astype(np.float32)
        if depth_key:
            try:
                with h5py.File(BytesIO(_get(bucket, depth_key)), "r") as f:
                    d = f["COD"]
                    od = _sample(d[:], (rows - 0.5) / 2, (cols - 0.5) / 2)
                    depth = od.astype(np.float32) * float(d.attrs["scale_factor"][0])
                    depth[od == d.attrs["_FillValue"][0]] = np.nan
            except Exception:
                depth = None  # nice to have
    when = dt.datetime.strptime(scan(key), "%Y%j%H%M").replace(tzinfo=_UTC)
    return temp, mask, depth, when


def _himawari_band(keys: list[str]) -> tuple[np.ndarray, dict]:
    """A full-disk picture in Himawari Standard Data: ten bz2 files, each a
    strip with a chain of binary header blocks in front."""
    with ThreadPoolExecutor(5) as pool:
        parts = list(pool.map(
            lambda k: bz2.decompress(_get("noaa-himawari9", k)), keys))
    full = np.full((5500, 5500), 65535, np.uint16)
    info = {}
    for part in parts:
        at, blocks = 0, {}
        for _ in range(struct.unpack_from("<H", part, 3)[0]):
            number, length = struct.unpack_from("<BH", part, at)
            blocks[number] = at
            at += length
        ncols, nlines = struct.unpack_from("<HH", part, blocks[2] + 5)
        if ncols != 5500:
            raise CloudSourceError("Himawari: not a 2 km picture")
        first = struct.unpack_from("<H", part, blocks[7] + 5)[0]
        start = struct.unpack_from("<I", part, 70)[0]
        full[first - 1:first - 1 + nlines] = np.frombuffer(
            part, "<u2", ncols * nlines, start).reshape(nlines, ncols)
        names = ("sub_lon", "cfac", "lfac", "coff", "loff")
        info.update(zip(names, struct.unpack_from("<dIIff", part, blocks[3] + 3)))
        names = ("band", "microns", "bits", "bad", "outside", "gain", "const",
                 "c0", "c1", "c2")
        info.update(zip(names, struct.unpack_from("<HdHHHddddd", part, blocks[5] + 3)))
    return full, info


def _himawari(sector: _Sector):
    """(temperature K, near-infrared reflectance or None, scan time)"""
    now = dt.datetime.now(_UTC)
    for back in range(0, 70, 10):
        t = now - dt.timedelta(minutes=back)
        t = t.replace(minute=t.minute // 10 * 10, second=0, microsecond=0)
        keys = _list("noaa-himawari9", f"AHI-L1b-FLDK/{t:%Y/%m/%d/%H%M}/")
        ir = [k for k in keys if "_B13_" in k]
        near = [k for k in keys if "_B05_" in k]
        if len(ir) == 10:
            break
    else:
        raise CloudSourceError("Himawari: no pictures in the last hour")

    s = sector
    across = np.degrees(np.arctan2(s.sy, s.sx))
    down = np.degrees(np.arcsin(-s.sz / np.sqrt(s.sx**2 + s.sy**2 + s.sz**2)))

    def place(full, info):
        return _sample(full, info["loff"] + down * (info["lfac"] / 65536) - 1,
                       info["coff"] + across * (info["cfac"] / 65536) - 1)

    full, i = _himawari_band(ir)
    radiance = np.arange(65536) * i["gain"] + i["const"]
    radiance = np.where(radiance > 0, radiance, np.nan) * 1e6
    wave, h, c, k = i["microns"] * 1e-6, 6.62607e-34, 2.99792458e8, 1.380649e-23
    t_eff = h * c / (k * wave * np.log(2 * h * c * c / (wave**5 * radiance) + 1))
    table = (i["c0"] + i["c1"] * t_eff + i["c2"] * t_eff**2).astype(np.float32)
    table[[i["bad"], i["outside"]]] = np.nan
    temp = table[place(full, i)]

    reflect = None
    if len(near) == 10:
        try:
            full, i = _himawari_band(near)
            table = ((np.arange(65536) * i["gain"] + i["const"]) * i["c0"]
                     ).astype(np.float32)
            table[[i["bad"], i["outside"]]] = np.nan
            reflect = table[place(full, i)]
        except Exception:
            reflect = None
    return temp, reflect, t


# Grey level of EUMETSAT's infrared pictures -> kelvin. The server doesn't
# publish the scale; measured against NOAA's mosaic of the same hour
# (2026-12-26 09Z), it is close to linear.
_METEOSAT = {
    "Meteosat 0": ("mtg_fd:ir105_hrfi", "msg_fes:clm",
                   [1, 15, 25, 41, 67, 97, 158, 190, 255],
                   [305, 296.5, 292, 285.5, 275, 261.5, 236, 222, 194]),
    "Meteosat 45E": ("msg_iodc:ir108", "msg_iodc:clm",
                     [1, 7, 16, 25, 47, 94, 133, 200, 227, 254],
                     [303, 299.5, 296, 292.5, 284.5, 271, 257, 233, 221, 209]),
}


def _eumetsat_times() -> dict[str, dt.datetime]:
    resp = requests.get(_EUMETSAT_WMS, timeout=120, params={
        "service": "WMS", "request": "GetCapabilities", "version": "1.3.0"})
    resp.raise_for_status()
    found = re.findall(
        r"<Name>([^<]+)</Name>(?:(?!<Name>).)*?<Dimension name=\"time\""
        r"[^>]*default=\"([^\"]+)\"", resp.text, re.S)
    out = {}
    for name, when in found:
        try:
            out[name] = dt.datetime.fromisoformat(
                when.replace("Z", "+00:00"))
        except ValueError:
            continue
    return out


def _wms(layer: str, when: dt.datetime, sector: _Sector) -> Image.Image:
    per_deg = OUT_W / 360.0
    west = -180.0 + sector.x[0] / per_deg
    east = -180.0 + (sector.x[-1] + 1) / per_deg
    north = 90.0 - _ROWS[0] / per_deg
    south = 90.0 - (_ROWS[-1] + 1) / per_deg
    h, w = sector.shape
    resp = requests.get(_EUMETSAT_WMS, timeout=420, params={
        "service": "WMS", "request": "GetMap", "version": "1.3.0",
        "layers": layer, "styles": "", "format": "image/png",
        "crs": "EPSG:4326", "bbox": f"{south},{west},{north},{east}",
        "width": w, "height": h, "time": f"{when:%Y-%m-%dT%H:%M:%SZ}"})
    resp.raise_for_status()
    if "image" not in resp.headers.get("content-type", ""):
        raise CloudSourceError(f"EUMETSAT {layer}: {resp.text[:200]}")
    im = Image.open(BytesIO(resp.content))
    im.load()
    if im.size != (w, h):
        raise CloudSourceError(f"EUMETSAT {layer}: {im.size} instead of {(w, h)}")
    return im


def _meteosat(name: str, sector: _Sector, times: dict):
    """(temperature K, cloud 0/1 or None, scan time)"""
    ir_layer, mask_layer, grey, kelvin = _METEOSAT[name]
    when = times[ir_layer]
    if dt.datetime.now(_UTC) - when > dt.timedelta(hours=2):
        raise CloudSourceError(f"{name}: newest picture is from {when:%d %H:%M}Z")
    # The mask closest in time to the infrared picture (15-minute steps).
    mask_when = min(times.get(mask_layer, when),
                    when.replace(minute=when.minute // 15 * 15))
    with ThreadPoolExecutor(2) as pool:
        ir = pool.submit(_wms, ir_layer, when, sector)
        cm = pool.submit(_wms, mask_layer, mask_when, sector)
        level = np.asarray(ir.result().convert("L"))
        temp = np.interp(np.arange(256), grey, kelvin).astype(np.float32)[level]
        temp[level == 0] = np.nan
        try:  # white = cloud, green / blue = clear land / sea
            rgb = np.asarray(cm.result().convert("RGB"))
            mask = (rgb.min(axis=2) > 200).astype(np.float32)
            if not 0.2 < mask.mean() < 0.97:
                mask = None  # the picture's colours aren't what they were
        except Exception:
            mask = None
    return temp, mask, when


# ------------------------------------------------------------ data to cloud

def _soften(a: np.ndarray, radius: float) -> np.ndarray:
    im = Image.fromarray((np.clip(a, 0, 1) * 255).astype(np.uint8))
    return np.asarray(im.filter(ImageFilter.GaussianBlur(radius))
                      ).astype(np.float32) / 255.0


def _cloud_from_mask(temp, mask, depth, clear) -> np.ndarray:
    """The agency says where; infrared and optical depth say how thick."""
    cold = clear - temp
    look = 0.42 + 0.58 * _ramp(cold, 6.0, 42.0) ** 0.8
    if depth is not None:
        solid = 1.0 - np.exp(-0.16 * np.nan_to_num(depth, nan=4.0))
        look = np.maximum(_ramp(cold, 12.0, 45.0) ** 0.8, 0.25 + 0.70 * solid)
    return _soften(mask, 0.8) * look


def _cloud_from_infrared(temp, clear, start) -> np.ndarray:
    span = np.interp(clear, [235, 262, 285], [26, 32, 42]).astype(np.float32)
    return _ramp(clear - temp, start, start + span) ** 0.7


def _low_sea_cloud(reflect, sector: _Sector, when, land) -> np.ndarray:
    """At 1.6 microns open sea is black and water cloud bright, in daylight
    and away from the sun's glare."""
    from earthwall.sun import subsolar_point
    sun_lat, sun_lon = (math.radians(v) for v in subsolar_point(when)[:2])
    lat = np.radians(_LAT[_ROWS]).astype(np.float32)[:, None]
    lon = np.radians(sector.lon).astype(np.float32)[None]
    normal = (np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon),
              np.broadcast_to(np.sin(lat), sector.shape))
    sun = (math.cos(sun_lat) * math.cos(sun_lon),
           math.cos(sun_lat) * math.sin(sun_lon), math.sin(sun_lat))
    sub = math.radians(sector.sub_lon)
    sat = [6.611 * v for v in (math.cos(sub), math.sin(sub), 0.0)]
    view = [s - n for s, n in zip(sat, normal)]
    length = np.sqrt(sum(v * v for v in view))
    mu_sun = sum(n * s for n, s in zip(normal, sun))
    mu_view = sum(n * v for n, v in zip(normal, view)) / length
    glare = 2 * mu_sun * mu_view - sum(s * v for s, v in zip(sun, view)) / length
    glare = np.degrees(np.arccos(np.clip(glare, -1, 1)))

    bright = np.nan_to_num(reflect, nan=0.0) / np.maximum(mu_sun, 0.15)
    return (0.9 * _ramp(bright, 0.07, 0.45) ** 0.8 * _ramp(mu_sun, 0.12, 0.30)
            * _ramp(glare, 18.0, 34.0) * (1.0 - land))


def build(base: Image.Image) -> tuple[Image.Image, dt.datetime, dict]:
    """(layer, time of the oldest satellite picture in it, {satellite: its
    time or what went wrong}). `base` is cloudgen's hourly layer."""
    now = dt.datetime.now(_UTC)
    hour = now.replace(minute=0, second=0, microsecond=0)
    slots = cloudgen._slots_around(hour)
    cloudgen._ensure_history([s for s, _ in slots], 15.0)
    land_grid = cloudgen._land()
    clear_grid, start_grid = cloudgen._clear_ground(slots, land_grid)

    alpha = np.asarray(base.getchannel("A").resize(
        (OUT_W, OUT_H), Image.BICUBIC)).copy()
    report: dict = {}
    times: list[dt.datetime] = []

    # EUMETSAT needs minutes, the others seconds: start it first, and work
    # through the rest one by one to keep memory and CPU use low.
    with ThreadPoolExecutor(2) as pool:
        def meteosat(name):
            sector = _Sector(*SATELLITES[name])
            return sector, _meteosat(name, sector, when_eu.result())

        with ThreadPoolExecutor(1) as first:
            when_eu = first.submit(_eumetsat_times)
            waiting = {n: pool.submit(meteosat, n) for n in _METEOSAT}
            for name in ("GOES-18", "GOES-19", "Himawari-9", *_METEOSAT):
                try:
                    if name in waiting:
                        sector, (temp, mask, when) = waiting.pop(name).result()
                        depth = reflect = None
                    elif name == "Himawari-9":
                        sector = _Sector(*SATELLITES[name])
                        temp, reflect, when = _himawari(sector)
                        mask = depth = None
                    else:
                        sector = _Sector(*SATELLITES[name])
                        temp, mask, depth, when = _goes(
                            "noaa-goes" + name[-2:], sector)
                        reflect = None
                    clear = sector.cut(clear_grid)
                    if mask is not None:
                        cloud = _cloud_from_mask(temp, mask, depth, clear)
                    else:
                        cloud = _cloud_from_infrared(
                            temp, clear, sector.cut(start_grid))
                    if reflect is not None:
                        low = _low_sea_cloud(reflect, sector, when,
                                             sector.cut(land_grid))
                        cloud = 1.0 - (1.0 - cloud) * (1.0 - low)
                    weight = np.where(np.isfinite(temp), sector.weight, 0.0)
                    where = np.ix_(_ROWS, sector.cols)
                    old = alpha[where].astype(np.float32)
                    # Each border fades between two satellites, so blend
                    # against the untouched base: add this one's difference.
                    changes = weight * (np.nan_to_num(cloud) * 250.0 - _base_part(
                        base, sector))
                    alpha[where] = np.clip(old + changes + 0.5, 0, 255).astype(np.uint8)
                    report[name] = when
                    times.append(when)
                except Exception as e:  # its area keeps the hourly layer
                    report[name] = f"{type(e).__name__}: {e}"[:200]
    if not times:
        raise CloudSourceError(f"no satellite could be read: {report}")
    return cloudgen._shade(alpha.astype(np.float32) / 250.0), min(times), report


def _base_part(base: Image.Image, sector: _Sector) -> np.ndarray:
    big = np.asarray(base.getchannel("A").resize((OUT_W, OUT_H), Image.BICUBIC))
    return big[_ROWS][:, sector.cols].astype(np.float32)
