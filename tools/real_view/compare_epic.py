"""
Real view beside real photographs of the whole Earth, taken in the same
minute by NASA's EPIC camera, 1.5 million km away.

    python tools/real_view/compare_epic.py OUT 2026-12-21:11,16 2026-10-27:12

For each day (and the hours of it, UTC; without hours: the photo nearest to
12:00) it builds Real view for the minute of the photo and writes to OUT:

    epic_DAY_HOUR.jpg   photo left, Real view right, seen from the same spot
    epic.csv            average colour of cloud, sea, forest, desert in both

EPIC's photos come out a few days late. The satellites' own archives go back
at least two months, so past days can be compared at any time. One photo costs about
200-500 MB and 3-5 minutes. The app's own pictures are not touched.
"""
from __future__ import annotations

import csv
import datetime as dt
import importlib
import io
import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from earthwall import cloudgen, realview as rv  # noqa: E402
from earthwall.sun import subsolar_point  # noqa: E402

render = importlib.import_module("earthwall.render")
EPIC = "https://epic.gsfc.nasa.gov"
N = 800  # size of one globe in the output
SIDE = N / 2 - 10


def photo_of(entry: dict, day: str) -> tuple[np.ndarray, tuple]:
    data = rv._fetch(f"{EPIC}/archive/natural/{day.replace('-', '/')}/png/"
                     f"{entry['image']}.png")
    im = Image.open(io.BytesIO(data)).convert("RGB")
    ys, xs = np.where(np.asarray(im).max(2) > 18)
    middle = tuple((np.percentile(v, 0.05) + np.percentile(v, 99.95)) / 2
                   for v in (ys, xs))
    radius = (np.ptp(ys) + np.ptp(xs)) / 4
    return np.asarray(im.filter(ImageFilter.GaussianBlur(1.5))), (*middle, radius)


def globe(lat0: float, lon0: float):
    """(x, y, latitude, longitude, distance from the middle squared) of each
    pixel of a globe seen from far above (lat0, lon0)."""
    row, col = np.mgrid[0:N, 0:N]
    x, y = (col - N / 2 + 0.5) / SIDE, -(row - N / 2 + 0.5) / SIDE
    r2 = x * x + y * y
    z = np.sqrt(np.clip(1 - r2, 0, 1))
    a, b = np.radians(lat0), np.radians(lon0)
    lat = np.arcsin(np.clip(y * np.cos(a) + z * np.sin(a), -1, 1))
    lon = b + np.arctan2(x, z * np.cos(a) - y * np.sin(a))
    return x, y, np.degrees(lat), (np.degrees(lon) + 180) % 360 - 180, r2


def at(world: np.ndarray, lat, lon) -> np.ndarray:
    h, w = world.shape[:2]
    return world[((90 - lat) / 180 * h).astype(int).clip(0, h - 1),
                 ((lon + 180) / 360 * w).astype(int) % w]


def clouds_of(when: dt.datetime) -> np.ndarray:
    """Like rv._clouds_now(), for a moment in the past."""
    layer = cloudgen.build(when.replace(minute=0, second=0, microsecond=0))
    alpha = layer.getchannel("A").resize((rv.W, rv.H), Image.BICUBIC)
    return np.asarray(alpha).astype(np.float32) / 250.0


def compare(entry: dict, day: str, out: Path) -> list[list]:
    when = dt.datetime.fromisoformat(entry["date"]).replace(tzinfo=dt.timezone.utc)
    spot = entry["centroid_coordinates"]
    x, y, lat, lon, r2 = globe(spot["lat"], spot["lon"])

    picture, (cy, cx, radius) = photo_of(entry, day)
    photo = picture[(cy - y * radius).round().astype(int).clip(0, picture.shape[0] - 1),
                    (cx + x * radius).round().astype(int).clip(0, picture.shape[1] - 1)]
    rv._clouds_now = lambda: clouds_of(when)
    light, dark, report, _ = rv.build(when + dt.timedelta(minutes=3))
    sub_lat, sub_lon = subsolar_point(when)[:2]
    world = render._composite_real_view(light, dark, sub_lat, sub_lon)
    ours = at(np.asarray(world.resize((2048, 1024), Image.BOX)), lat, lon)
    photo, ours = photo.copy(), ours.copy()
    photo[r2 > 1] = ours[r2 > 1] = 0

    both = Image.fromarray(np.hstack([photo, ours]))
    draw = ImageDraw.Draw(both)
    draw.text((8, 8), f"NASA EPIC photograph, {when:%Y-%m-%d %H:%M} UTC", fill=(255, 255, 0))
    draw.text((N + 8, 8), "Real view, same minute", fill=(255, 255, 0))
    both.save(out / f"epic_{day}_{when:%H}.jpg", quality=91)

    # Clouds move between the scans and stand elsewhere seen at a slant, so
    # compare averages over about 100 km, away from the rim.
    def soft(a):
        return np.asarray(Image.fromarray(a).filter(ImageFilter.GaussianBlur(7))).astype(float)

    p, o = soft(photo), soft(ours)
    inside, land = r2 < 0.75, ~at(rv._sea(), lat, lon)
    plain = inside & (p.mean(2) < 90)
    warm = p[..., 0] - p[..., 2]
    np.savez_compressed(out / "work" / f"epic_{day}_{when:%H}.npz", photo=photo, ours=ours,
                        lat=lat.astype(np.float32), lon=lon.astype(np.float32), r2=r2)
    rows = []
    for name, where in (("everything", inside), ("cloud", inside & (p.min(2) > 120)),
                        ("sea", plain & ~land), ("forest", plain & land & (warm < 15)),
                        ("desert", inside & land & (warm > 30))):
        if where.sum() < 300:
            continue
        a, b = p[where].mean(0).round().astype(int), o[where].mean(0).round().astype(int)
        off = float(np.abs(p - o)[where].mean().round(1))
        rows.append([f"{when:%Y-%m-%d %H:%M}", name, *a, *b, off])
        print(f"  {name:11s} photo {a}  Real view {b}  typically {off} apart")
    missing = {k: v for k, v in report.items() if isinstance(v, str)}
    if missing:
        print("  missing:", missing)
    return rows


def main() -> None:
    out = Path(sys.argv[1])
    work = out / "work"  # not the app's own folder
    work.mkdir(parents=True, exist_ok=True)
    rv.DIR = work
    cloudgen.CACHE_DIR = work / "clouds"
    rows = []
    for arg in sys.argv[2:]:
        day, _, hours = arg.partition(":")
        photos = json.loads(rv._fetch(f"{EPIC}/api/natural/date/{day}"))
        if not photos:
            print(day, "no photos (yet)")
            continue
        for hour in hours.split(",") if hours else ["12"]:
            entry = min(photos, key=lambda e: abs(
                int(e["date"][11:13]) + int(e["date"][14:16]) / 60 - int(hour)))
            print(entry["date"], flush=True)
            try:
                rows += compare(entry, day, out)
            except Exception as e:  # the other photos can still go
                print("  failed:", type(e).__name__, e)
    path = out / "epic.csv"
    new = not path.exists()
    with open(path, "a", newline="") as f:
        writer = csv.writer(f)
        if new:
            writer.writerow(["time", "what", "photo_r", "photo_g", "photo_b",
                             "ours_r", "ours_g", "ours_b", "apart"])
        writer.writerows(rows)


if __name__ == "__main__":
    main()
