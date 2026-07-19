"""
Font discovery for label rendering.

Instead of hardcoding one font path, this module scans the system's font
directories once at startup, groups fonts by family (DejaVu Sans, Liberation
Sans, Noto Sans, etc.) and style (Regular/Bold/Italic/BoldItalic), and
caches the results in memory. The city dialog uses `list_families()` to
build a dropdown; the renderer uses `resolve()` to turn a
(family, style, size) tuple into an actual PIL FreeTypeFont.

Everything is best-effort: if the requested family isn't available, we
fall back through DejaVu Sans (near-universal), then Liberation Sans,
then any monospace-or-sans-ish thing we can find, then PIL's default
bitmap font. Rendering never fails just because a font is missing.
"""
from __future__ import annotations

import os
import re
import sys
from functools import lru_cache
from pathlib import Path

from PIL import ImageFont

# Directories to scan. Covers Debian/Ubuntu, Fedora, Arch, and per-user
# fonts. Non-existent entries are skipped silently.
_FONT_DIRS = [
    "/usr/share/fonts",
    "/usr/local/share/fonts",
    str(Path.home() / ".fonts"),
    str(Path.home() / ".local/share/fonts"),
]
if sys.platform == "win32":
    _FONT_DIRS += [
        os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""),
                     r"Microsoft\Windows\Fonts"),  # per-user installs
    ]

# The classic Windows core fonts don't follow the Family-Style.ttf naming
# convention the filename parser understands (arialbd.ttf, segoeuib.ttf,
# ...), so they're registered explicitly by filename instead.
_WINDOWS_CORE_FONTS = {
    "Segoe UI": {"Regular": "segoeui.ttf", "Bold": "segoeuib.ttf",
                  "Italic": "segoeuii.ttf", "BoldItalic": "segoeuiz.ttf"},
    "Arial": {"Regular": "arial.ttf", "Bold": "arialbd.ttf",
               "Italic": "ariali.ttf", "BoldItalic": "arialbi.ttf"},
    "Calibri": {"Regular": "calibri.ttf", "Bold": "calibrib.ttf",
                 "Italic": "calibrii.ttf", "BoldItalic": "calibriz.ttf"},
    "Verdana": {"Regular": "verdana.ttf", "Bold": "verdanab.ttf",
                 "Italic": "verdanai.ttf", "BoldItalic": "verdanaz.ttf"},
    "Tahoma": {"Regular": "tahoma.ttf", "Bold": "tahomabd.ttf"},
    "Georgia": {"Regular": "georgia.ttf", "Bold": "georgiab.ttf",
                 "Italic": "georgiai.ttf", "BoldItalic": "georgiaz.ttf"},
    "Times New Roman": {"Regular": "times.ttf", "Bold": "timesbd.ttf",
                         "Italic": "timesi.ttf", "BoldItalic": "timesbi.ttf"},
    "Trebuchet MS": {"Regular": "trebuc.ttf", "Bold": "trebucbd.ttf",
                      "Italic": "trebucit.ttf", "BoldItalic": "trebucbi.ttf"},
    "Consolas": {"Regular": "consola.ttf", "Bold": "consolab.ttf",
                  "Italic": "consolai.ttf", "BoldItalic": "consolaz.ttf"},
    "Courier New": {"Regular": "cour.ttf", "Bold": "courbd.ttf",
                     "Italic": "couri.ttf", "BoldItalic": "courbi.ttf"},
    "Impact": {"Regular": "impact.ttf"},
}

# Curated list of families to surface in the picker, in preference order.
# Others are still discoverable via full-name entry, but this keeps the
# dropdown from having 200 items on a well-populated system.
_PREFERRED_FAMILIES = [
    "DejaVu Sans", "DejaVu Serif", "DejaVu Sans Mono",
    "Liberation Sans", "Liberation Serif", "Liberation Mono",
    "Noto Sans", "Noto Serif", "Noto Sans Mono",
    "Ubuntu", "Ubuntu Mono", "Ubuntu Condensed",
    "Cantarell", "Carlito", "Caladea",
    "FreeSans", "FreeSerif", "FreeMono",
]
if sys.platform == "win32":
    _PREFERRED_FAMILIES = [
        "Segoe UI", "Arial", "Calibri", "Verdana", "Tahoma",
        "Georgia", "Times New Roman", "Trebuchet MS", "Consolas",
        "Courier New",
    ] + _PREFERRED_FAMILIES

STYLES = ["Regular", "Bold", "Italic", "BoldItalic"]


def _parse_font_filename(path: Path) -> tuple[str, str] | None:
    """Parse a font-family and style from a filename like
    'LiberationSans-BoldItalic.ttf' or 'DejaVuSans-Bold.ttf'.
    Returns (family, style) or None if we can't guess sensibly."""
    stem = path.stem
    # Some fonts use underscores or spaces; normalise to hyphen splits.
    for sep in ("_", " "):
        stem = stem.replace(sep, "-")

    parts = stem.split("-")
    if not parts:
        return None

    # Detect style suffix from the last chunk.
    last = parts[-1].lower()
    style = "Regular"
    if last in ("bold",):
        style = "Bold"; parts = parts[:-1]
    elif last in ("italic", "oblique"):
        style = "Italic"; parts = parts[:-1]
    elif last in ("bolditalic", "boldoblique"):
        style = "BoldItalic"; parts = parts[:-1]
    elif last in ("regular", "roman", "book", "medium"):
        # Skip the marker, keep the family part.
        parts = parts[:-1]

    if not parts:
        return None

    # Turn "LiberationSans" -> "Liberation Sans" by splitting on
    # lower-then-upper transitions.
    family_raw = "-".join(parts)
    family = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", family_raw)
    family = family.replace("-", " ").strip()

    # Reunite known compound family names that get chopped by the naive
    # camelCase split. E.g. "DejaVu Sans" comes out as "Deja Vu Sans"
    # otherwise, which then no longer matches _PREFERRED_FAMILIES.
    compound_fixes = {
        "Deja Vu": "DejaVu",
        "Free Sans": "FreeSans",
        "Free Serif": "FreeSerif",
        "Free Mono": "FreeMono",
    }
    for wrong, right in compound_fixes.items():
        if family.startswith(wrong):
            family = right + family[len(wrong):]
    return family, style


@lru_cache(maxsize=1)
def _scan_fonts() -> dict[str, dict[str, str]]:
    """Return {family: {style: path}}.  Cached for the lifetime of the process."""
    families: dict[str, dict[str, str]] = {}
    for base in _FONT_DIRS:
        base_path = Path(base)
        if not base_path.exists():
            continue
        # Windows core fonts first: their filenames (arialbd.ttf, ...)
        # defeat the generic parser below, so register them explicitly.
        for family, styles in _WINDOWS_CORE_FONTS.items():
            for style, filename in styles.items():
                path = base_path / filename
                if path.exists():
                    families.setdefault(family, {}).setdefault(style, str(path))
        for ttf in base_path.rglob("*.ttf"):
            parsed = _parse_font_filename(ttf)
            if not parsed:
                continue
            family, style = parsed
            families.setdefault(family, {})
            # Prefer the first path we see for a given family+style, so
            # /usr/share overrides don't get shadowed by user fonts.
            families[family].setdefault(style, str(ttf))
    return families


def list_families() -> list[str]:
    """Available font family names, with preferred ones first."""
    found = _scan_fonts()
    preferred = [f for f in _PREFERRED_FAMILIES if f in found]
    others = sorted(f for f in found if f not in _PREFERRED_FAMILIES)
    return preferred + others


def available_styles(family: str) -> list[str]:
    """Which of Regular/Bold/Italic/BoldItalic are actually installed
    for a given family. Always includes Regular so the UI never shows an
    empty style list."""
    fonts = _scan_fonts().get(family, {})
    styles = [s for s in STYLES if s in fonts]
    if not styles:
        styles = ["Regular"]
    return styles


def _fallback_font_path() -> str | None:
    """Absolute last-resort: any sans-ish font we can find, for use when
    the user's chosen family isn't installed at all."""
    for family in ("DejaVu Sans", "Liberation Sans", "Noto Sans", "FreeSans",
                    "Segoe UI", "Arial", "Calibri", "Tahoma", "Verdana"):
        fonts = _scan_fonts().get(family, {})
        for style in ("Regular", "Bold"):
            if style in fonts:
                return fonts[style]
    # Really last resort: return the first font found at all.
    for family_fonts in _scan_fonts().values():
        for path in family_fonts.values():
            return path
    return None


def resolve(family: str, style: str, size: int) -> ImageFont.FreeTypeFont:
    """Load a font as a PIL FreeTypeFont, falling back gracefully if the
    requested family/style isn't installed. `size` is in pixels."""
    size = max(6, int(size))

    fonts_for_family = _scan_fonts().get(family, {})
    path = fonts_for_family.get(style)

    if path is None:
        # Try alternative style within the same family (e.g. requested Bold
        # but only Regular exists).
        for alt in ("Regular", "Bold", "Italic", "BoldItalic"):
            if alt in fonts_for_family:
                path = fonts_for_family[alt]
                break

    if path is None:
        path = _fallback_font_path()

    if path is None:
        return _default_font(size)

    try:
        return ImageFont.truetype(path, size)
    except (OSError, ValueError):
        return _default_font(size)


def _default_font(size: int):
    """PIL's built-in font as the true last resort - sized, where the
    Pillow version allows it (>= 10.1 ships a scalable embedded font;
    older versions return the fixed ~10px bitmap font, which is what made
    labels unreadably small when no system font was found at all)."""
    try:
        return ImageFont.load_default(size)
    except TypeError:
        return ImageFont.load_default()


DEFAULT_FAMILY = "Segoe UI" if sys.platform == "win32" else "DejaVu Sans"
