"""
Multi-monitor detection and virtual-desktop geometry.

Everything Phase 2 (multi-monitor support) needs to know about the user's
displays is derived from here so the rest of the code never has to touch
Qt's QScreen API directly. That means:

- Renderer, wallpaper applier, and preview UI all share one consistent
  view of "what monitors exist and where they sit relative to each
  other" - no surprises where the preview shows one layout and the
  wallpaper composes a different one.
- Falling back gracefully when Qt isn't available (unit tests, CLI use)
  is a single try/except at import time; callers get a sensible
  single-monitor layout instead of a hard crash.

Coordinate system
-----------------
All rectangles use Qt's virtual-desktop coordinates: (x, y, w, h) where
(0, 0) is the top-left of the *primary* monitor, and other monitors sit
at whatever offset the user's OS reports (negative x/y is normal - a
monitor placed to the left of primary has x < 0). We deliberately do NOT
normalise to non-negative coordinates here; the diagonal-layout case
(EarthView-04.jpg) depends on preserving that raw geometry so the void-
fill areas map onto the correct pixels of the final spanned image.
"""
from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass, field
from typing import List


@dataclass
class Monitor:
    """A single physical display."""
    index: int
    name: str
    x: int
    y: int
    width: int
    height: int
    is_primary: bool = False

    @property
    def aspect(self) -> float:
        return self.width / max(1, self.height)

    @property
    def rect(self) -> tuple[int, int, int, int]:
        return self.x, self.y, self.width, self.height


@dataclass
class MonitorLayout:
    """The full set of monitors plus the virtual-desktop bounding box.

    `virtual_*` is the smallest axis-aligned rectangle that contains
    every monitor - it's what the spanned wallpaper image must cover.
    For a single monitor this equals that monitor's rect. For a diagonal
    two-monitor setup it's larger than the union of the two rects (the
    'void' between them is what void_fill paints)."""
    monitors: List[Monitor] = field(default_factory=list)
    virtual_x: int = 0
    virtual_y: int = 0
    virtual_width: int = 1920
    virtual_height: int = 1080

    @property
    def count(self) -> int:
        return len(self.monitors)

    @property
    def is_multi(self) -> bool:
        return self.count > 1

    @property
    def virtual_aspect(self) -> float:
        return self.virtual_width / max(1, self.virtual_height)

    def primary(self) -> Monitor:
        for m in self.monitors:
            if m.is_primary:
                return m
        return self.monitors[0] if self.monitors else _fallback_monitor()

    def local_rect(self, m: Monitor) -> tuple[int, int, int, int]:
        """Monitor rect translated so the virtual desktop's top-left is
        (0, 0) - i.e. its position in the composed wallpaper image."""
        return (m.x - self.virtual_x, m.y - self.virtual_y, m.width, m.height)


def _fallback_monitor() -> Monitor:
    return Monitor(0, "primary", 0, 0, 1920, 1080, is_primary=True)


def _fallback_layout() -> MonitorLayout:
    m = _fallback_monitor()
    return MonitorLayout([m], m.x, m.y, m.width, m.height)


def _native_layout() -> MonitorLayout:
    """Build a MonitorLayout without Qt, from the native enumeration
    below (Win32 / xrandr). Used by headless callers (CLI, tests) so
    they see the real display geometry instead of the 1920x1080
    fallback whenever a display is actually reachable."""
    mons = enumerate_monitors()
    if not mons:
        return _fallback_layout()
    monitors = [Monitor(index=i, name=f"Display {i + 1}",
                        x=m["x"], y=m["y"],
                        width=m["width"], height=m["height"],
                        is_primary=m["primary"])
                for i, m in enumerate(mons)]
    if not any(m.is_primary for m in monitors):
        monitors[0].is_primary = True
    min_x = min(m.x for m in monitors)
    min_y = min(m.y for m in monitors)
    max_x = max(m.x + m.width for m in monitors)
    max_y = max(m.y + m.height for m in monitors)
    return MonitorLayout(monitors=monitors, virtual_x=min_x, virtual_y=min_y,
                         virtual_width=max_x - min_x,
                         virtual_height=max_y - min_y)


def detect_layout() -> MonitorLayout:
    """Enumerate the current display layout. Safe to call even when Qt
    isn't imported or no display is available - returns a sensible single
    1920x1080 primary as a fallback."""
    try:
        from PySide6.QtWidgets import QApplication
    except Exception:
        return _native_layout()

    app = QApplication.instance()
    if app is None:
        # Callers running headless (CLI, unit tests) - don't spin up a Qt
        # app just to introspect screens. Enumerate natively instead.
        return _native_layout()

    try:
        screens = app.screens()
    except Exception:
        return _fallback_layout()
    if not screens:
        return _fallback_layout()

    try:
        primary = app.primaryScreen()
    except Exception:
        primary = None

    monitors: list[Monitor] = []
    for i, s in enumerate(screens):
        try:
            g = s.geometry()
            w, h = g.width(), g.height()
            # A screen can momentarily report a zero/negative size while
            # Windows is mid-reconfiguration (exactly when the user flips
            # to 'Extend these displays'). Skip such phantom screens
            # rather than letting a 0 propagate into a divisor later.
            if w <= 0 or h <= 0:
                continue
            try:
                name = s.name() or f"Display {i + 1}"
            except Exception:
                name = f"Display {i + 1}"
            monitors.append(Monitor(
                index=i, name=name,
                x=g.x(), y=g.y(), width=w, height=h,
                is_primary=(s is primary),
            ))
        except Exception:
            # One bad screen shouldn't sink detection of the others.
            continue

    if not monitors:
        return _fallback_layout()
    # Guarantee at least one monitor is flagged primary (on some setups
    # primaryScreen() can be None right after a hot-plug).
    if not any(m.is_primary for m in monitors):
        monitors[0].is_primary = True

    # Virtual desktop bounding box - min corner to max corner across ALL
    # monitors. Preserves negative offsets (monitor left/above primary).
    min_x = min(m.x for m in monitors)
    min_y = min(m.y for m in monitors)
    max_x = max(m.x + m.width for m in monitors)
    max_y = max(m.y + m.height for m in monitors)
    vw, vh = max_x - min_x, max_y - min_y
    if vw <= 0 or vh <= 0:  # paranoia - should be impossible now
        return _fallback_layout()
    return MonitorLayout(
        monitors=monitors,
        virtual_x=min_x, virtual_y=min_y,
        virtual_width=vw, virtual_height=vh,
    )


# ---------- settings-schema helpers ---------------------------------------
#
# Per-monitor placement settings live under settings["monitor_configs"] as
# a dict keyed by monitor index (as a string, for JSON friendliness). This
# is the data model the placement UI (2.4) reads from and writes back to.

DEFAULT_MONITOR_CONFIG = {
    "zoom": 1.0,        # 1.0 = fit the whole map into the screen
    # Per-monitor focal point (used in "independent" mode only). In mirror
    # / span modes the global settings["center_lon"] / ["center_lat"]
    # apply to everything; independent mode gives each screen its own.
    "center_lon": 0.0,
    "center_lat": 0.0,
    # Absolute pixel position of the map's top-left corner within the
    # virtual desktop. 0 = "auto-centre" (renderer chooses); non-zero
    # pins to exact pixels. Only relevant in span mode.
    "map_pos_x": 0,
    "map_pos_y": 0,
    "offset_x": 0.0,    # -1.0..+1.0, fraction of screen width; +ve = pan right
    "offset_y": 0.0,    # -1.0..+1.0, fraction of screen height; +ve = pan down
    "void_fill_color": "#000000",
    "void_fill_image": None,  # optional path; overrides color when set
}


def monitor_config_for(settings: dict, monitor_index: int) -> dict:
    """Return the placement config for a given monitor, filling in any
    missing keys with defaults. Never mutates `settings`."""
    all_cfgs = settings.get("monitor_configs") or {}
    cfg = dict(DEFAULT_MONITOR_CONFIG)
    cfg.update(all_cfgs.get(str(monitor_index), {}))
    return cfg


def set_monitor_config(settings: dict, monitor_index: int, cfg: dict) -> None:
    """Store a per-monitor config back into settings dict (in-place)."""
    all_cfgs = dict(settings.get("monitor_configs") or {})
    all_cfgs[str(monitor_index)] = cfg
    settings["monitor_configs"] = all_cfgs


# ---------- native (Qt-free) enumeration ----------------------------------
#
# Windows uses the Win32 monitor APIs; Linux parses xrandr. This backs
# _native_layout() above for headless callers, and virtual_desktop_bounds()
# which the Windows wallpaper applier needs even inside the GUI (span mode
# pre-rolls the image against the OS-reported desktop origin, which must
# match what Explorer sees, not Qt's device-independent coordinates).
# Everything degrades to a sensible fallback rather than raising - a
# wrong-sized wallpaper beats no wallpaper.

FALLBACK_RESOLUTION = (3840, 2160)

# xrandr geometry token: WIDTHxHEIGHT+X+Y (offsets can be negative).
_XRANDR_GEOM = re.compile(r"(\d+)x(\d+)([+-]\d+)([+-]\d+)")


def _windows_monitors() -> list[dict]:
    import ctypes
    import ctypes.wintypes as wt

    try:
        # Without per-monitor DPI awareness the coordinates come back
        # scaled/virtualized on mixed-DPI setups, which breaks span
        # geometry. Fails harmlessly if the host process (e.g. Qt) has
        # already set awareness.
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

    monitors: list[dict] = []
    proc_type = ctypes.WINFUNCTYPE(
        ctypes.c_int, wt.HMONITOR, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM)

    def _cb(_hmon, _hdc, lprect, _lparam):
        r = lprect.contents
        monitors.append({
            "x": r.left, "y": r.top,
            "width": r.right - r.left, "height": r.bottom - r.top,
            # On Windows the primary monitor's origin is (0, 0) by definition.
            "primary": r.left == 0 and r.top == 0,
        })
        return 1

    ctypes.windll.user32.EnumDisplayMonitors(0, 0, proc_type(_cb), 0)
    return monitors


def _xrandr_monitors() -> list[dict]:
    out = subprocess.run(["xrandr"], capture_output=True, text=True,
                         check=True).stdout
    monitors: list[dict] = []
    for line in out.splitlines():
        if " connected" not in line:
            continue
        m = _XRANDR_GEOM.search(line)
        if not m:
            continue
        w, h, x, y = (int(g) for g in m.groups())
        monitors.append({"x": x, "y": y, "width": w, "height": h,
                         "primary": "primary" in line})
    return monitors


def enumerate_monitors() -> list[dict]:
    """List of {x, y, width, height, primary} dicts in desktop coordinates.
    Empty list if enumeration fails."""
    try:
        if sys.platform == "win32":
            return _windows_monitors()
        return _xrandr_monitors()
    except Exception:
        return []


def primary_resolution() -> tuple[int, int]:
    """Resolution of the primary monitor (first monitor if none is marked
    primary), falling back to 4K."""
    monitors = enumerate_monitors()
    for mon in monitors:
        if mon["primary"]:
            return mon["width"], mon["height"]
    if monitors:
        return monitors[0]["width"], monitors[0]["height"]
    return FALLBACK_RESOLUTION


def virtual_desktop_bounds() -> tuple[int, int, int, int]:
    """(x, y, width, height) bounding box of all monitors combined. The
    origin can be negative (a monitor left of / above the primary)."""
    monitors = enumerate_monitors()
    if not monitors:
        return (0, 0, *FALLBACK_RESOLUTION)
    x0 = min(m["x"] for m in monitors)
    y0 = min(m["y"] for m in monitors)
    x1 = max(m["x"] + m["width"] for m in monitors)
    y1 = max(m["y"] + m["height"] for m in monitors)
    return x0, y0, x1 - x0, y1 - y0
