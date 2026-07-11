"""
Monitor enumeration, shared by the CLI and the GUI (which previously each
carried their own copy of primary-resolution detection). Windows uses the
Win32 monitor APIs; Linux parses xrandr. Everything degrades to a 4K
fallback rather than raising - a wrong-sized wallpaper beats no wallpaper.
"""
from __future__ import annotations

import re
import subprocess
import sys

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


def fullscreen_app_active() -> bool:
    """True when the foreground window covers an entire monitor - i.e. a
    game or video running fullscreen/borderless. Used to skip automatic
    wallpaper renders so they never steal frames from a game (nobody can
    see the wallpaper right then anyway). Windows-only; elsewhere returns
    False."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False

        # The desktop/shell themselves cover the monitor - not a game.
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls, 256)
        if cls.value in ("Progman", "WorkerW", "Shell_TrayWnd",
                          "Shell_SecondaryTrayWnd"):
            return False

        rect = wt.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return False

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT),
                        ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]

        MONITOR_DEFAULTTONEAREST = 2
        hmon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return False

        mon = info.rcMonitor
        # A maximized (non-fullscreen) window stops at the taskbar, so
        # requiring full coverage of the monitor rect keeps this to true
        # fullscreen/borderless windows.
        return (rect.left <= mon.left and rect.top <= mon.top
                and rect.right >= mon.right and rect.bottom >= mon.bottom)
    except Exception:
        return False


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
