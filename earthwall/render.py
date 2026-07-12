"""
Renders a single equirectangular Earth wallpaper frame: day map and night
(city-lights) map blended together along the real-time day/night
terminator, with optional labeled markers for chosen cities, an optional
live cloud layer, and support for re-centering the map on any longitude.
"""
from __future__ import annotations

import math
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .sun import subsolar_point
from .moon import moon_phase, sublunar_point, illuminated_fraction
from . import maps as maps_module
from . import planets as planets_module
from . import projections as projections_module

# center_mode "view_<body>" -> the planets.viewpoint() body key.
VIEWPOINT_CENTER_MODES = {f"view_{body}": body for body in planets_module.BODIES}

# Decoding the source JPEGs is a fixed cost on every render regardless of
# the requested output size. Since the same map set is typically
# re-rendered many times in a row (auto-update timer, a burst of preview
# renders while tweaking settings), keep the decoded originals in memory
# rather than re-reading and re-decoding from disk every time. Capped at a
# couple of sets: with high-resolution maps (10800x5400) a decoded pair is
# ~250 MB, so "unbounded" stopped being harmless.
_MAP_CACHE: dict[str, tuple[Image.Image, Image.Image]] = {}
_MAP_CACHE_MAX = 2

# LANCZOS-downsampling a 10800-wide source to the working size is itself
# expensive enough to notice on every render, so the resized copies are
# cached too, keyed by (map_id, working size). A handful of entries covers
# the sizes actually in play (preview + wallpaper).
_RESIZED_CACHE: dict[tuple[str, int, int], tuple[Image.Image, Image.Image]] = {}
_RESIZED_CACHE_MAX = 6


# Resized working copies also persist to disk, so the first render after
# a (re)start doesn't have to decode + LANCZOS the 10800x5400 sources
# again - it loads the exact working-size JPEGs from the last run.
_SCALED_DIR = Path.home() / ".cache" / "earthwall" / "scaled"

RESIZE_FILTERS = {"lanczos": Image.LANCZOS, "bicubic": Image.BICUBIC,
                  "bilinear": Image.BILINEAR, "box": Image.BOX}


def _resolve_entry(map_id: str) -> tuple[str, dict]:
    available = maps_module.list_map_sets()
    if not available:
        # Fresh checkout - the imagery is downloaded, not shipped.
        raise RuntimeError(
            "No map images installed. Download the built-in maps from the "
            "Maps tab (or run tools/fetch_hires_maps.py).")
    if map_id not in available:
        map_id = next(iter(available))
    return map_id, available[map_id]


def _load_maps(map_id: str) -> tuple[str, Image.Image, Image.Image]:
    """Returns (resolved_map_id, day, night) at full source resolution."""
    map_id, entry = _resolve_entry(map_id)
    if map_id in _MAP_CACHE:
        return map_id, *_MAP_CACHE[map_id]

    day = Image.open(entry["day_path"]).convert("RGB")
    night = Image.open(entry["night_path"]).convert("RGB")
    if night.size != day.size:
        night = night.resize(day.size, Image.LANCZOS)

    while len(_MAP_CACHE) >= _MAP_CACHE_MAX:
        _MAP_CACHE.pop(next(iter(_MAP_CACHE)))
    _MAP_CACHE[map_id] = (day, night)
    return map_id, day, night


def _scaled_paths(map_id: str, entry: dict, eq_w: int, eq_h: int,
                  filter_name: str) -> tuple[Path, Path]:
    """Disk-cache filenames keyed on source mtime (stale after the map is
    re-downloaded) and the resize filter."""
    try:
        stamp = int(entry["day_path"].stat().st_mtime)
    except OSError:
        stamp = 0
    base = f"{map_id}_{eq_w}x{eq_h}_{filter_name}_{stamp}"
    return _SCALED_DIR / f"{base}_day.jpg", _SCALED_DIR / f"{base}_night.jpg"


def _load_maps_at(map_id: str, eq_w: int, eq_h: int,
                  cap_to_source: bool = False,
                  filter_name: str = "lanczos") -> tuple[Image.Image, Image.Image]:
    map_id, entry = _resolve_entry(map_id)
    if cap_to_source:
        # Header-only read; no point upsampling past the source - the
        # warp would just be magnifying invented pixels.
        with Image.open(entry["day_path"]) as probe:
            src_w = probe.size[0]
        if eq_w > src_w:
            eq_w, eq_h = src_w, src_w // 2

    key = (map_id, eq_w, eq_h)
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
    map_id, day, night = _load_maps(map_id)
    if day.size != (eq_w, eq_h):
        day = day.resize((eq_w, eq_h), resample)
        night = night.resize((eq_w, eq_h), resample)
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


def _store_resized(key, pair) -> None:
    while len(_RESIZED_CACHE) >= _RESIZED_CACHE_MAX:
        _RESIZED_CACHE.pop(next(iter(_RESIZED_CACHE)))
    _RESIZED_CACHE[key] = pair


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
                     twilight_width_deg: float) -> np.ndarray:
    # Deliberately independent of center_lon: this mask is applied to the
    # day/night source images in their original (pre-roll) pixel layout,
    # where pixel j always represents true longitude -180 + j/width*360
    # regardless of how the final image will later be re-centered. The
    # re-centering itself happens afterwards via _roll_longitude on the
    # already-correctly-blended composite - mixing the two would shift
    # the terminator to the wrong place (and it did, until this fix).
    lons = np.linspace(-180, 180, width, endpoint=False) + 180 / width
    lats = np.linspace(90, -90, height, endpoint=False) - 90 / height * -1
    lat_grid, lon_grid = np.meshgrid(np.radians(lats), np.radians(lons), indexing="ij")

    sub_lat_r = math.radians(sub_lat)
    sub_lon_r = math.radians(sub_lon)

    cos_zenith = (
        np.sin(lat_grid) * math.sin(sub_lat_r)
        + np.cos(lat_grid) * math.cos(sub_lat_r) * np.cos(lon_grid - sub_lon_r)
    )

    half_width = math.sin(math.radians(twilight_width_deg))
    mask = np.clip((cos_zenith + half_width) / (2 * half_width), 0.0, 1.0)
    mask = mask * mask * (3 - 2 * mask)
    return mask.astype(np.float32)


def _composite_day_night(day_img: Image.Image, night_img: Image.Image,
                          sub_lat: float, sub_lon: float,
                          twilight_width_deg: float,
                          twilight_glow: bool = False,
                          night_light_brightness: float = 1.0,
                          moon_lat: float | None = None,
                          moon_lon: float | None = None,
                          moon_illum: float = 0.0,
                          moon_glow_intensity: float = 0.0,
                          shadow_brightness: float = 0.12) -> Image.Image:
    w, h = day_img.size
    mask = _day_night_mask(w, h, sub_lat, sub_lon, twilight_width_deg)[:, :, None]

    day_arr = np.asarray(day_img, dtype=np.float32)
    night_arr = np.asarray(night_img, dtype=np.float32) * night_light_brightness

    # How much of the day map still shows through Earth's shadow: 0 keeps
    # the night side pitch black (city lights only), higher values leave
    # the shadowed surface faintly visible like a moonlit photo.
    dim_day = day_arr * shadow_brightness
    night_layer = np.maximum(night_arr, dim_day)

    out = day_arr * mask + night_layer * (1 - mask)

    if twilight_glow:
        # A warm atmospheric tint concentrated on the terminator itself:
        # mask*(1-mask) peaks at the day/night midpoint and is zero in
        # full day and full night, so the glow hugs the twilight band.
        band = mask * (1.0 - mask) * 4.0
        tint = np.array([255.0, 140.0, 70.0], dtype=np.float32)
        out = out + band * 0.35 * (tint - out)

    if moon_glow_intensity > 0 and moon_illum > 0 and moon_lat is not None:
        # A soft, pale light on the night side wherever the Moon is above
        # the horizon - the same great-circle zenith math as the sun's
        # day/night mask, just fainter, cooler-toned, and confined to the
        # already-dark side of the composite via (1 - mask).
        moon_mask = _day_night_mask(w, h, moon_lat, moon_lon, 12.0)
        # Squaring the "how dark is it here" term keeps the glow mostly out
        # of the dusk/dawn twilight band, where it would otherwise muddy
        # the terminator's own colors - moonlight only really reads once
        # the sky is properly dark.
        night_depth = (1 - mask) ** 2
        moon_light = (moon_mask * moon_illum * moon_glow_intensity)[:, :, None] * night_depth
        moon_tint = np.array([190.0, 205.0, 230.0], dtype=np.float32)
        out = out + moon_light * 55.0 * (moon_tint / 255.0)

    return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8), mode="RGB")


def _apply_clouds(base: Image.Image, cloud_layer: Image.Image, center_lon: float,
                   opacity: float, night_mask: np.ndarray | None = None,
                   night_darken: float = 0.0) -> Image.Image:
    cloud_layer = cloud_layer.resize(base.size, Image.LANCZOS)
    cloud_layer = _roll_longitude(cloud_layer, center_lon)

    r, g, b, a = cloud_layer.split()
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


def _lonlat_to_xy(lon: float, lat: float, width: int, height: int, center_lon: float) -> tuple[int, int]:
    rel_lon = ((lon - center_lon + 180) % 360) - 180
    x = (rel_lon + 180) / 360 * width
    y = (90 - lat) / 180 * height
    return int(x), int(y)


def _load_font(size: int) -> ImageFont.FreeTypeFont:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ]
    for path in candidates:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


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
    it renders identically for every projection. Public (used outside this
    module too): it's a corner-of-the-*whole-screen* decoration, not a
    per-hemisphere/per-monitor marker, so callers that compose several
    sub-renders into one final image (Antipode, per-monitor tiling) should
    suppress `show_moon` in each sub-render and call this once on the
    fully-assembled result instead - see render._render_globe_antipode and
    gui_worker.RenderWorker._render_per_monitor."""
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


def _draw_city_markers(img: Image.Image, cities: list[dict], now_utc: datetime,
                        xy_fn, time_format: str = "24h",
                        show_name: bool = True,
                        show_time: bool = True) -> Image.Image:
    """xy_fn(lon, lat) -> (x, y) canvas coords, or None if the point isn't
    visible in the current projection (e.g. far side of the globe view).
    The label shows name and/or local time (12 h or 24 h clock); with both
    off only the dot is drawn."""
    draw = ImageDraw.Draw(img, "RGBA")
    w, h = img.size
    font_size = max(11, w // 220)
    font = _load_font(font_size)
    fmt = "%I:%M %p" if time_format == "12h" else "%H:%M"

    for city in cities:
        pos = xy_fn(city["lon"], city["lat"])
        if pos is None:
            continue
        x, y = pos

        color = tuple(city.get("color", (255, 210, 60)))
        marker_r = max(3, font_size // 3)

        draw.ellipse(
            [x - marker_r, y - marker_r, x + marker_r, y + marker_r],
            fill=(*color, 255), outline=(20, 20, 20, 255), width=2,
        )

        parts = []
        if show_name:
            parts.append(city["name"])
        if show_time:
            try:
                local = now_utc.astimezone(ZoneInfo(city["tz"])).strftime(fmt)
                # %I zero-pads the hour; "07:15 PM" reads worse than "7:15 PM"
                parts.append(local.lstrip("0") or local)
            except Exception:
                parts.append("--:--")
        if not parts:
            continue  # dot only
        label = "  ".join(parts)
        text_bbox = draw.textbbox((0, 0), label, font=font)
        tw, th = text_bbox[2] - text_bbox[0], text_bbox[3] - text_bbox[1]
        pad_x, pad_y = 8, 5

        label_x = x + marker_r + 8
        if label_x + tw + pad_x * 2 > w:
            label_x = x - marker_r - 8 - tw - pad_x * 2
        label_y = y - th // 2 - pad_y

        box = [label_x, label_y, label_x + tw + pad_x * 2, label_y + th + pad_y * 2]
        draw.rounded_rectangle(box, radius=6, fill=(15, 15, 20, 165))
        draw.text((label_x + pad_x, label_y + pad_y - text_bbox[1]), label,
                   font=font, fill=(255, 255, 255, 255))

    return img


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


def _draw_hurricanes(img: Image.Image, storms: list[dict], xy_fn) -> Image.Image:
    """Active tropical cyclones (see weather.get_hurricanes): a red ring
    marker with the storm's name and classification/intensity label."""
    draw = ImageDraw.Draw(img, "RGBA")
    w = img.size[0]
    font = _load_font(max(11, w // 220))
    r = max(6, w // 220)

    for storm in storms:
        pos = xy_fn(storm["lon"], storm["lat"])
        if pos is None:
            continue
        x, y = pos
        # Cyclone symbol: bold outer ring + eye.
        draw.ellipse([x - r, y - r, x + r, y + r],
                     outline=(255, 60, 40, 240), width=max(2, r // 3))
        draw.ellipse([x - r // 3, y - r // 3, x + r // 3, y + r // 3],
                     fill=(255, 60, 40, 240))

        label = storm["name"]
        kt = storm.get("intensity_kt")
        if kt:
            label += f"  {storm.get('classification', '')} {int(kt)}kt".rstrip()
        bbox = draw.textbbox((0, 0), label, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        pad = 5
        lx = x + r + 6
        if lx + tw + pad * 2 > img.size[0]:
            lx = x - r - 6 - tw - pad * 2
        ly = y - th // 2 - pad
        draw.rounded_rectangle([lx, ly, lx + tw + pad * 2, ly + th + pad * 2],
                               radius=5, fill=(80, 10, 10, 175))
        draw.text((lx + pad, ly + pad - bbox[1]), label, font=font,
                  fill=(255, 230, 225, 255))
    return img


def _draw_earthquakes(img: Image.Image, quakes: list[dict], xy_fn) -> Image.Image:
    """Recent earthquakes (see weather.get_earthquakes): translucent
    orange dots scaled by magnitude; only strong quakes (M6+) get a text
    label so a busy day doesn't wallpaper the map in text."""
    draw = ImageDraw.Draw(img, "RGBA")
    w = img.size[0]
    font = _load_font(max(10, w // 260))

    for quake in sorted(quakes, key=lambda q: q.get("mag") or 0):
        pos = xy_fn(quake["lon"], quake["lat"])
        if pos is None:
            continue
        x, y = pos
        mag = quake.get("mag") or 0.0
        r = max(2, int(w / 900 * max(1.0, mag - 2.0)))
        draw.ellipse([x - r, y - r, x + r, y + r],
                     fill=(255, 140, 0, 110), outline=(255, 90, 0, 200), width=1)
        if mag >= 6.0:
            label = f"M{mag:.1f}"
            bbox = draw.textbbox((0, 0), label, font=font)
            draw.text((x + r + 3, y - (bbox[3] - bbox[1]) // 2 - bbox[1]),
                      label, font=font, fill=(255, 200, 120, 255),
                      stroke_width=2, stroke_fill=(0, 0, 0, 200))
    return img


def _render_globe_antipode(width: int, height: int, cities: list[dict],
                            center_lon: float, center_lat: float,
                            shared_kwargs: dict, pace) -> Image.Image:
    """"Globe: Day & Night (Antipode)" - two ordinary globe renders side by
    side: the user's chosen viewpoint (left) and its antipode, the point
    diametrically opposite it on Earth (right) - reusing the single-globe
    pipeline unchanged for each half, so every effect (atmosphere, clouds,
    markers...) just works. The antipode of (lat, lon) is (-lat, lon+180);
    since a globe view only ever shows one hemisphere, that's exactly the
    center point of the hemisphere hidden on the left."""
    left_w = width // 2
    right_w = width - left_w
    anti_lon = ((center_lon + 360.0) % 360.0) - 180.0
    anti_lat = -center_lat

    # The moon-phase icon is a corner-of-the-whole-screen decoration, not
    # a per-hemisphere marker - suppress it in both halves and draw it
    # once on the fully composited canvas below, so "top right" means the
    # top right of the whole two-globe image, not of whichever half.
    show_moon = shared_kwargs["show_moon"]
    moon_position = shared_kwargs["moon_position"]
    sub_kwargs = dict(shared_kwargs, show_moon=False)

    left = render_image(left_w, height, cities, projection="globe",
                        center_mode="fixed", lat_mode="custom",
                        center_lon=center_lon, center_lat=center_lat,
                        pace=pace, **sub_kwargs)
    right = render_image(right_w, height, cities, projection="globe",
                         center_mode="fixed", lat_mode="custom",
                         center_lon=anti_lon, center_lat=anti_lat,
                         pace=pace, **sub_kwargs)

    canvas = Image.new("RGB", (width, height))
    canvas.paste(left, (0, 0))
    canvas.paste(right, (left_w, 0))
    if show_moon:
        canvas = draw_moon_overlay(canvas, shared_kwargs["when"], moon_position)
    return canvas


def render_image(width: int, height: int,
           cities: list[dict], when: datetime | None = None,
           map_id: str = "blue_marble_july", center_lon: float = 0.0,
           twilight_width_deg: float = 7.0,
           cloud_layer: Image.Image | None = None,
           cloud_opacity: float = 0.35,
           projection: str = "equirectangular",
           center_mode: str = "fixed",
           background: tuple[int, int, int] = (0, 0, 0),
           show_moon: bool = False,
           moon_position: str = "top_right",
           show_stars: bool = False,
           star_density: float = 1.0,
           twilight_glow: bool = False,
           zoom: float = 1.0,
           center_lat: float = 0.0,
           lat_mode: str = "object",
           straight_equator: bool = False,
           fill_screen: bool = False,
           fill_poles: bool = True,
           globe_view_distance_km: float = 0.0,
           rotation_speed_deg_per_min: float = 1.0,
           night_cloud_darken: float = 0.0,
           night_light_brightness: float = 1.0,
           atmosphere_glow: bool = False,
           atmosphere_glow_intensity: float = 1.0,
           moon_glow_intensity: float = 0.0,
           show_sun_marker: bool = False,
           show_moon_marker: bool = False,
           hurricanes: list[dict] | None = None,
           earthquakes: list[dict] | None = None,
           shadow_brightness: float = 0.12,
           marker_time_format: str = "24h",
           marker_show_name: bool = True,
           marker_show_time: bool = True,
           resize_filter: str = "lanczos",
           warp_sampling: str = "bilinear",
           pace=None) -> Image.Image:
    """Render one wallpaper frame and return it as a PIL image.

    `center_mode`: "fixed" uses `center_lon`/`center_lat` as-is;
    "subsolar" centers the map on the sun (permanent noon in the middle);
    "antisolar" centers on the night side; "sublunar" centers on the point
    directly under the moon; "antilunar" centers on its antipode;
    "rotating" drifts the center longitude continuously, derived from the
    wall clock so it needs no persisted state. `lat_mode` decides what
    the view's latitude follows: "object" tracks the followed object's
    latitude in the sun/moon/storm modes (so e.g. the globe is viewed
    from directly above the subsolar point - fully lit, no visible
    shadow) and uses `center_lat` otherwise; "equator" pins the view
    latitude to 0° while longitude still follows the object; "custom"
    always uses `center_lat`.
    `projection` picks how the flat equirectangular composite is warped
    onto the canvas; `background` fills the area outside non-rectangular
    projections (globe, ellipses) unless `show_stars` replaces it with a
    star field. `zoom` and `center_lat` apply to every projection: zoom
    crops in around the map center, and a non-zero center latitude rotates
    the whole view on the sphere (an oblique aspect - clicking the north
    pole really does look down from above the pole). With
    `straight_equator` the view latitude pans instead of tilting: the
    projection keeps its normal equatorial aspect (the equator stays a
    straight horizontal line, nothing warps) and the camera just slides
    up/down it so `center_lat` sits at the middle of the screen.
    `globe_view_distance_km`, when > 0, switches the globe from an
    orthographic view (infinitely far away, the default) to a real
    perspective view from that altitude above the surface - the closer
    the distance, the less of the sphere is visible within the same-size
    disc (a low-orbit view is a tight zoomed-in cap; a lunar-distance view
    is nearly a full hemisphere, same as orthographic). `projection`
    "globe_antipode" renders two ordinary globe views side by side: the
    chosen viewpoint, and its antipode (the diametrically opposite point).
    `fill_screen`
    continues the projection past its own edges at the same scale - the
    world wraps across ±180° and over the poles until the canvas edge -
    so no background/black space is visible (the globe is the exception:
    there's nothing beyond its limb, so it keeps its background). With
    `fill_poles` off the wrap is east-west only - the area past the poles
    keeps the background instead of showing over-the-pole content.
    `hurricanes`/`earthquakes` are pre-fetched event lists (see
    weather.py) drawn as markers; center_mode "storm" follows the
    strongest active hurricane (falling back to `center_lon`/`center_lat`
    when there are no active storms). center_mode "view_<body>" (sun,
    moon, mercury, venus, mars, jupiter, saturn, uranus, neptune) centers
    the view on that body's real current sub-point on Earth *and*
    overrides `globe_view_distance_km` with its real current distance
    (see planets.viewpoint) - a live, auto-tracking "what does Earth look
    like from Mars right now" viewpoint, recomputed every render.
    """
    when = when or datetime.now().astimezone()
    sub_lat, sub_lon = subsolar_point(when)
    moon_lat, moon_lon = sublunar_point(when)
    moon_illum = illuminated_fraction(moon_phase(when))

    follow_lat_target = None
    if center_mode == "subsolar":
        center_lon = sub_lon
        follow_lat_target = sub_lat
    elif center_mode == "antisolar":
        center_lon = ((sub_lon + 360) % 360) - 180
        follow_lat_target = -sub_lat
    elif center_mode == "sublunar":
        center_lon = moon_lon
        follow_lat_target = moon_lat
    elif center_mode == "antilunar":
        center_lon = ((moon_lon + 360) % 360) - 180
        follow_lat_target = -moon_lat
    elif center_mode == "rotating":
        # Wall-clock-derived so restarts/pauses need no saved rotation
        # state: the view is a pure function of the current time.
        minutes = when.timestamp() / 60.0
        center_lon = ((minutes * rotation_speed_deg_per_min) % 360.0 + 180.0) % 360.0 - 180.0
    elif center_mode == "storm" and hurricanes:
        strongest = max(hurricanes, key=lambda s: s.get("intensity_kt") or 0)
        center_lon = strongest["lon"]
        follow_lat_target = strongest["lat"]
    elif center_mode in VIEWPOINT_CENTER_MODES:
        follow_lat_target, center_lon, globe_view_distance_km = (
            planets_module.viewpoint(VIEWPOINT_CENTER_MODES[center_mode], when))
    if lat_mode == "equator":
        center_lat = 0.0
    elif lat_mode == "object" and follow_lat_target is not None:
        center_lat = follow_lat_target
    # "custom" (and "object" with no tracked target) keeps center_lat

    zoom = max(projections_module.ZOOM_MIN,
               min(projections_module.ZOOM_MAX, float(zoom)))
    center_lat = max(-90.0, min(90.0, float(center_lat)))

    if projection == "globe_antipode":
        keys = ("map_id", "when", "twilight_width_deg", "cloud_layer",
                "cloud_opacity", "background", "show_moon", "moon_position",
                "show_stars", "star_density", "twilight_glow", "zoom",
                "night_cloud_darken", "night_light_brightness",
                "atmosphere_glow", "atmosphere_glow_intensity",
                "moon_glow_intensity", "show_sun_marker", "show_moon_marker",
                "hurricanes", "earthquakes", "shadow_brightness",
                "marker_time_format", "marker_show_name", "marker_show_time",
                "resize_filter", "warp_sampling", "globe_view_distance_km")
        _local = locals()
        shared = {k: _local[k] for k in keys}
        return _render_globe_antipode(width, height, cities, center_lon,
                                      center_lat, shared, pace)

    proj = projections_module.resolve(projection)
    if proj.id == "globe" and globe_view_distance_km:
        proj = projections_module.Globe(globe_view_distance_km)
    # The plain equirectangular fast path fills the screen by stretching;
    # with extend enabled we skip it so the map keeps its true 2:1 shape
    # and the empty bands are filled by continuing the world instead.
    plain_equirect = (proj.id == "equirectangular"
                      and zoom == 1.0 and center_lat == 0.0
                      and not fill_screen)
    pan_y = 0.0
    if center_lat != 0.0:
        if straight_equator:
            # Pan, don't tilt: center the latitude by sliding the view up
            # the projection's normal aspect - the equator stays straight.
            # forward(0, lat) is where that latitude sits on the central
            # meridian in plane coordinates.
            result = proj.forward(0.0, math.radians(center_lat))
            if result is not None:
                pan_y = max(-proj.half_h, min(proj.half_h, result[1]))
        else:
            proj = projections_module.ObliqueAspect(proj, center_lat)

    # For the plain (unzoomed, untilted) equirectangular wallpaper the
    # composite IS the output, so work directly at the target size
    # (stretching 2:1 sources to the screen aspect, as this app always
    # has). For any other view the composite is an intermediate world map
    # that gets warped afterwards - that warp needs a true 2:1 source to
    # sample from, sized to the output so we don't do full
    # source-resolution work for a preview. When zoomed in, the warp
    # magnifies the source, so scale the intermediate up with the zoom
    # (capped, and never beyond the source's own resolution) to keep the
    # result sharp instead of blowing up already-downsampled pixels.
    if plain_equirect:
        eq_w, eq_h = width, height
    else:
        eq_h = max(height, width // 2)
        if zoom > 1.0:
            eq_h = int(eq_h * min(zoom, 4.0))
        eq_w = eq_h * 2

    # Downsample to the working size FIRST, before the per-pixel day/night
    # blend - the blend math (and the unsharp mask afterwards) then scales
    # with the requested output size instead of the full source resolution
    # every time. This is the difference between a "low-res preview"
    # actually being fast versus doing full-resolution work and throwing
    # most of it away at the final resize.
    day_img, night_img = _load_maps_at(map_id, eq_w, eq_h,
                                       cap_to_source=not plain_equirect,
                                       filter_name=resize_filter)
    if pace is not None:
        pace()

    composite = _composite_day_night(
        day_img, night_img, sub_lat, sub_lon, twilight_width_deg, twilight_glow,
        night_light_brightness=night_light_brightness,
        moon_lat=moon_lat, moon_lon=moon_lon, moon_illum=moon_illum,
        moon_glow_intensity=moon_glow_intensity,
        shadow_brightness=shadow_brightness)
    if pace is not None:
        pace()

    if cloud_layer is not None and night_cloud_darken > 0:
        # Same day/night mask used for the composite blend, rolled to match
        # the (not-yet-rolled) composite so clouds darken in the right place.
        night_mask_for_clouds = _day_night_mask(*composite.size, sub_lat, sub_lon,
                                                 twilight_width_deg)
    else:
        night_mask_for_clouds = None

    composite = _roll_longitude(composite, center_lon)
    composite = composite.filter(ImageFilter.UnsharpMask(radius=1.5, percent=60, threshold=2))
    if pace is not None:
        pace()

    if cloud_layer is not None:
        if night_mask_for_clouds is not None:
            night_mask_for_clouds = _roll_array_longitude(
                night_mask_for_clouds, center_lon, composite.size[0])
        composite = _apply_clouds(composite, cloud_layer, center_lon, cloud_opacity,
                                   night_mask=night_mask_for_clouds,
                                   night_darken=night_cloud_darken)

    if plain_equirect:
        final = composite

        def xy_fn(lon: float, lat: float):
            return _lonlat_to_xy(lon, lat, width, height, center_lon)
    else:
        background_layer = None
        if show_stars:
            background_layer = _star_field(width, height, star_density,
                                            background)
        if fill_screen:
            fit = "extend" if fill_poles else "extend_x"
        else:
            fit = "fit"
        # The warp grid only depends on these view parameters, so repeat
        # renders of an unchanged view can reuse it (see _WARP_CACHE).
        warp_key = (proj.id, round(center_lat, 3), round(zoom, 3), fit,
                    round(pan_y, 4), width, height)
        final, to_xy = projections_module.reproject(
            composite, proj, width, height, background, background_layer,
            zoom=zoom, fit=fit, pan_y=pan_y, sampling=warp_sampling,
            pace=pace, cache_key=warp_key)

        def xy_fn(lon: float, lat: float):
            rel_lon = ((lon - center_lon + 180) % 360) - 180
            return to_xy(rel_lon, lat)

        if proj.id == "globe" and atmosphere_glow:
            # Same plane->pixels factor reproject used (globe half_w = 1),
            # and sun coords relative to the map center like everything
            # sampled through proj.inverse.
            glow_scale = min(width, height) / 2.0 * zoom
            rel_sub_lon = ((sub_lon - center_lon + 180) % 360) - 180
            # With a straight-equator pan the disc center sits below/above
            # the canvas center by the pan distance.
            final = _draw_globe_atmosphere(final, proj, sub_lat, rel_sub_lon,
                                            width / 2.0,
                                            height / 2.0 + pan_y * glow_scale,
                                            glow_scale,
                                            atmosphere_glow_intensity)

    if earthquakes:
        final = _draw_earthquakes(final, earthquakes, xy_fn)
    if hurricanes:
        final = _draw_hurricanes(final, hurricanes, xy_fn)
    final = _draw_city_markers(final, cities, when.astimezone(), xy_fn,
                               time_format=marker_time_format,
                               show_name=marker_show_name,
                               show_time=marker_show_time)
    final = _draw_sky_markers(final, xy_fn, sub_lat, sub_lon, moon_lat, moon_lon,
                               show_sun_marker, show_moon_marker)

    if show_moon:
        final = draw_moon_overlay(final, when, moon_position)

    return final


def render(output_path: str | Path, width: int, height: int,
           cities: list[dict], **kwargs) -> None:
    """Render one wallpaper frame (see render_image for all options) and
    save it to `output_path`."""
    final = render_image(width, height, cities, **kwargs)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    final.save(output_path, quality=95)
