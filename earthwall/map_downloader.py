"""
Downloads the built-in map imagery. The repository deliberately ships no
map images - they're all freely downloadable (NASA Blue Marble / Black
Marble are public domain, the stylized map is Solar System Scope's CC BY
4.0 texture), so a fresh checkout fetches them on demand: the GUI's Maps
tab has a download button, and tools/fetch_hires_maps.py wraps the same
code for the command line.

Blue Marble day maps come from the 21600x10800 NASA originals and are
stored downscaled (default 10800x5400 - sharp enough for zoomed-in views
without making renders decode a 700 MB image); the night side is the
Black Marble 2016 composite, shared by every Blue Marble set and the
fallback night map for imported day-only maps.
"""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Callable

import requests
from PIL import Image

# The full-resolution sources are far past Pillow's decompression-bomb
# threshold (233 megapixels); these are trusted URLs we chose ourselves.
Image.MAX_IMAGE_PIXELS = None

REPO_ROOT = Path(__file__).resolve().parent.parent
MAPS_DIR = REPO_ROOT / "assets" / "maps"
DEFAULT_NIGHT_DIR = REPO_ROOT / "assets" / "default_night"

TARGET_WIDTH = 10800  # stored size for the Blue Marble sets (height = w/2)

EOIMAGES = "https://eoimages.gsfc.nasa.gov/images/imagerecords"

# Blue Marble Next Generation w/ topography and bathymetry, 21600x10800.
BLUE_MARBLE_DAY = {
    "blue_marble_march": f"{EOIMAGES}/73000/73630/world.topo.bathy.200403.3x21600x10800.jpg",
    "blue_marble_july": f"{EOIMAGES}/73000/73751/world.topo.bathy.200407.3x21600x10800.jpg",
    "blue_marble_september": f"{EOIMAGES}/73000/73801/world.topo.bathy.200409.3x21600x10800.jpg",
    "blue_marble_december": f"{EOIMAGES}/73000/73909/world.topo.bathy.200412.3x21600x10800.jpg",
}

# Black Marble 2016, 13500x6750 - shared night side for the sets above.
NIGHT_SOURCE = f"{EOIMAGES}/144000/144898/BlackMarble_2016_3km.jpg"

# Solar System Scope's stylized Earth textures (CC BY 4.0), used as-is.
STYLIZED_SOURCES = {
    "stylized_sss": {
        "day": "https://www.solarsystemscope.com/textures/download/2k_earth_daymap.jpg",
        "night": "https://www.solarsystemscope.com/textures/download/2k_earth_nightmap.jpg",
    },
}

# Rough total for the GUI's button label.
APPROX_TOTAL_MB = 125

ProgressFn = Callable[[str], None]


def builtin_set_ids() -> list[str]:
    return sorted(BLUE_MARBLE_DAY) + sorted(STYLIZED_SOURCES)


def missing_sets() -> list[str]:
    """Built-in sets whose day image isn't on disk yet."""
    return [set_id for set_id in builtin_set_ids()
            if not (MAPS_DIR / set_id / "day.jpg").exists()]


def _download(url: str, progress: ProgressFn, label: str) -> Path:
    """Stream a URL to a temp file with progress messages."""
    resp = requests.get(url, stream=True, timeout=120)
    resp.raise_for_status()
    total = int(resp.headers.get("Content-Length", 0))
    done = 0
    tmp = tempfile.NamedTemporaryFile(suffix=".jpg", delete=False)
    with tmp:
        for chunk in resp.iter_content(chunk_size=1 << 20):
            tmp.write(chunk)
            done += len(chunk)
            if total:
                progress(f"{label}: {done / 1e6:.0f} / {total / 1e6:.0f} MB")
            else:
                progress(f"{label}: {done / 1e6:.0f} MB")
    return Path(tmp.name)


def _resize_to(path: Path, width: int | None, progress: ProgressFn,
               label: str) -> Image.Image:
    img = Image.open(path).convert("RGB")
    if width and img.size != (width, width // 2):
        progress(f"{label}: resizing {img.size[0]}x{img.size[1]} "
                 f"-> {width}x{width // 2}")
        img = img.resize((width, width // 2), Image.LANCZOS)
    return img


def _write_map_image(img: Image.Image, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    img.save(dest, quality=90)


def download_builtin_maps(progress: ProgressFn = lambda _msg: None,
                          sets: list[str] | None = None,
                          width: int = TARGET_WIDTH,
                          force: bool = False) -> None:
    """Fetch every (missing, unless `force`) built-in map set. Raises on
    network failure - callers decide how to surface that."""
    wanted = sets if sets is not None else builtin_set_ids()

    night_img: Image.Image | None = None

    def get_night() -> Image.Image:
        nonlocal night_img
        if night_img is None:
            tmp = _download(NIGHT_SOURCE, progress, "Night lights (Black Marble)")
            night_img = _resize_to(tmp, width, progress, "Night lights")
            tmp.unlink()
        return night_img

    target = (width, width // 2)
    for set_id in wanted:
        map_dir = MAPS_DIR / set_id
        day_path = map_dir / "day.jpg"
        night_path = map_dir / "night.jpg"

        if set_id in BLUE_MARBLE_DAY:
            if force or not day_path.exists() or Image.open(day_path).size < target:
                tmp = _download(BLUE_MARBLE_DAY[set_id], progress, set_id)
                _write_map_image(_resize_to(tmp, width, progress, set_id), day_path)
                tmp.unlink()
                progress(f"{set_id}: day map installed")
            if force or not night_path.exists() or Image.open(night_path).size < target:
                _write_map_image(get_night(), night_path)
                progress(f"{set_id}: night map installed")
        elif set_id in STYLIZED_SOURCES:
            src = STYLIZED_SOURCES[set_id]
            if force or not day_path.exists():
                tmp = _download(src["day"], progress, set_id)
                _write_map_image(Image.open(tmp).convert("RGB"), day_path)
                tmp.unlink()
            if force or not night_path.exists():
                tmp = _download(src["night"], progress, f"{set_id} night")
                _write_map_image(Image.open(tmp).convert("RGB"), night_path)
                tmp.unlink()
            progress(f"{set_id}: installed")

    # Keep the fallback night map (paired with imported day-only maps) in
    # step with the Blue Marble night side.
    fallback = DEFAULT_NIGHT_DIR / "night.jpg"
    if force or not fallback.exists() or Image.open(fallback).size < target:
        _write_map_image(get_night(), fallback)
        progress("Fallback night map installed")

    progress("All map downloads finished")
