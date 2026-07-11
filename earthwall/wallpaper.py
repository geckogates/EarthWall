"""
Sets the freshly rendered image as the desktop wallpaper. Detects the
running desktop environment and dispatches to the right mechanism -
each DE has its own API for this, there's no standard.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

# Where the pre-span Windows wallpaper style is stashed so it can be put
# back when span mode is turned off (otherwise the user's own wallpapers
# would stay spanned forever after).
_STYLE_BACKUP_PATH = Path.home() / ".config" / "earthwall" / "wallpaper_style_backup.json"


def detect_desktop() -> str:
    if sys.platform == "win32":
        return "windows"

    xdg = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    session = os.environ.get("DESKTOP_SESSION", "").lower()
    combined = f"{xdg} {session}"

    if "gnome" in combined or "unity" in combined:
        return "gnome"
    if "kde" in combined or "plasma" in combined:
        return "kde"
    if "cinnamon" in combined:
        return "cinnamon"
    if "xfce" in combined:
        return "xfce"
    if "mate" in combined:
        return "mate"
    if "sway" in combined:
        return "sway"
    return "generic"


def _run(cmd: list[str]) -> bool:
    try:
        subprocess.run(cmd, check=True, capture_output=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def _windows_apply_span_style(span: bool) -> None:
    """Windows spans a wallpaper across monitors only when the registry
    wallpaper *style* says so (WallpaperStyle=22); SystemParametersInfoW
    alone doesn't control it. Entering span mode backs up the current
    style once and switches to Span; leaving it restores the backup."""
    import winreg

    key_path = r"Control Panel\Desktop"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0,
                             winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
            if span:
                if not _STYLE_BACKUP_PATH.exists():
                    backup = {}
                    for name in ("WallpaperStyle", "TileWallpaper"):
                        try:
                            backup[name] = winreg.QueryValueEx(key, name)[0]
                        except OSError:
                            pass
                    _STYLE_BACKUP_PATH.parent.mkdir(parents=True, exist_ok=True)
                    _STYLE_BACKUP_PATH.write_text(json.dumps(backup))
                winreg.SetValueEx(key, "WallpaperStyle", 0, winreg.REG_SZ, "22")
                winreg.SetValueEx(key, "TileWallpaper", 0, winreg.REG_SZ, "0")
            elif _STYLE_BACKUP_PATH.exists():
                backup = json.loads(_STYLE_BACKUP_PATH.read_text())
                for name, value in backup.items():
                    winreg.SetValueEx(key, name, 0, winreg.REG_SZ, str(value))
                _STYLE_BACKUP_PATH.unlink()
    except OSError:
        pass


def _prepare_span_image(image_path: str) -> str:
    """Windows tiles a spanned wallpaper starting at the *primary*
    monitor's top-left corner, wrapping around - so if any monitor sits
    left of / above the primary, the image (rendered to cover the virtual
    desktop bounding box) must be pre-rolled so each slice lands on the
    right monitor."""
    from .monitors import virtual_desktop_bounds

    vx, vy, _, _ = virtual_desktop_bounds()
    off_x, off_y = -vx, -vy  # primary origin's position within the image
    if off_x == 0 and off_y == 0:
        return image_path
    try:
        import numpy as np
        from PIL import Image

        arr = np.asarray(Image.open(image_path).convert("RGB"))
        arr = np.roll(arr, shift=(-off_y, -off_x), axis=(0, 1))
        out = str(Path(image_path).with_name("current_span.png"))
        Image.fromarray(arr).save(out)
        return out
    except Exception:
        return image_path


# IDesktopWallpaper (shobjidl_core.h) - the modern Windows wallpaper API.
_CLSID_DESKTOP_WALLPAPER = "{C2CF3110-460B-4159-AFA0-59C97DD087AB}"
_IID_IDESKTOP_WALLPAPER = "{B92B56A9-8B55-4E14-9A89-0199BBB6F93B}"
_DWPOS_SPAN = 5  # DESKTOP_WALLPAPER_POSITION


def _set_windows_wallpaper_com(image_path: str, span: bool) -> bool:
    """Set the wallpaper through the IDesktopWallpaper COM interface.

    Preferred over SystemParametersInfoW because Explorer reliably
    repaints even when the new image reuses the previous file's path
    (SPI_SETDESKWALLPAPER can silently skip the redraw in that case, which
    made 'Update Now' appear to do nothing), and because span is a
    first-class position here instead of a registry hack."""
    import ctypes

    class _GUID(ctypes.Structure):
        _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort),
                    ("d3", ctypes.c_ushort), ("d4", ctypes.c_ubyte * 8)]

    ole32 = ctypes.oledll.ole32  # raises OSError on failed HRESULTs

    # COM must be initialised on the calling thread (renders happen on a
    # GUI worker thread). S_OK/S_FALSE need a balancing CoUninitialize;
    # a negative HRESULT (e.g. RPC_E_CHANGED_MODE) must not be balanced.
    hr = ctypes.windll.ole32.CoInitialize(None)
    need_uninit = hr >= 0
    try:
        clsid, iid = _GUID(), _GUID()
        ole32.CLSIDFromString(_CLSID_DESKTOP_WALLPAPER, ctypes.byref(clsid))
        ole32.CLSIDFromString(_IID_IDESKTOP_WALLPAPER, ctypes.byref(iid))

        ptr = ctypes.c_void_p()
        ole32.CoCreateInstance(ctypes.byref(clsid), None, 0x17,  # CLSCTX_ALL
                               ctypes.byref(iid), ctypes.byref(ptr))
        # Vtable: 0-2 IUnknown; 3 SetWallpaper; 10 SetPosition;
        # 11 GetPosition; the rest unused here.
        vtbl = ctypes.cast(
            ptr.value,
            ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p * 19))).contents.contents

        def _method(index, *argtypes):
            proto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)
            return proto(vtbl[index])

        release = _method(2)
        set_wallpaper = _method(3, ctypes.c_wchar_p, ctypes.c_wchar_p)
        set_position = _method(10, ctypes.c_int)
        get_position = _method(11, ctypes.POINTER(ctypes.c_int))
        try:
            if span:
                # Back up the user's own position once so leaving span
                # mode can put it back (mirrors the old registry backup).
                if not _STYLE_BACKUP_PATH.exists():
                    pos = ctypes.c_int()
                    if get_position(ptr, ctypes.byref(pos)) == 0:
                        _STYLE_BACKUP_PATH.parent.mkdir(parents=True, exist_ok=True)
                        _STYLE_BACKUP_PATH.write_text(
                            json.dumps({"com_position": pos.value}))
                set_position(ptr, _DWPOS_SPAN)
            elif _STYLE_BACKUP_PATH.exists():
                backup = json.loads(_STYLE_BACKUP_PATH.read_text())
                if "com_position" in backup:
                    set_position(ptr, int(backup["com_position"]))
                    _STYLE_BACKUP_PATH.unlink()
                else:
                    # Backup written by the older registry-based span path.
                    _windows_apply_span_style(False)

            # NULL monitor id = set on all monitors.
            return set_wallpaper(ptr, None, image_path) == 0
        finally:
            release(ptr)
    except OSError:
        return False
    finally:
        if need_uninit:
            ctypes.windll.ole32.CoUninitialize()


def _spi_fresh_path(image_path: str) -> str:
    """SPI_SETDESKWALLPAPER can silently skip the repaint when the new
    image reuses a path Explorer has cached a wallpaper bitmap under
    before (the classic 'wallpaper never updates' failure) - and that
    cache isn't necessarily keyed only on the *immediately preceding*
    path: a two-way alternation between just "_a"/"_b" still revisits a
    previously-cached path every other update, which is exactly why
    "Update Now" would work once and then appear to do nothing on every
    subsequent click within the same running session, while relaunching
    the app (which starts a fresh alternation from a path Explorer
    hadn't seen in a while) appeared to "fix" it.

    Sidestep the whole class of caching bug by never reusing a path at
    all: copy the render to a filename suffixed with an ever-increasing
    counter, and prune old numbered copies so the cache directory
    doesn't grow without bound."""
    src = Path(image_path)
    counter_file = src.with_name(src.stem + "_counter.txt")

    try:
        n = int(counter_file.read_text().strip())
    except (OSError, ValueError):
        n = 0
    n += 1

    target = src.with_name(f"{src.stem}_{n}{src.suffix}")
    try:
        shutil.copyfile(src, target)
    except OSError:
        return image_path

    try:
        counter_file.write_text(str(n))
    except OSError:
        pass

    # Keep only the most recent couple of numbered copies around.
    prefix = src.stem + "_"
    for old in src.parent.glob(f"{prefix}*{src.suffix}"):
        rest = old.stem[len(prefix):]
        if not rest.isdigit():
            continue
        if int(rest) <= n - 2:
            try:
                old.unlink()
            except OSError:
                pass

    return str(target)


def _force_desktop_repaint() -> None:
    """SystemParametersInfoW(SPI_SETDESKWALLPAPER) reliably updates the
    stored wallpaper setting (confirmed via SPI_GETDESKWALLPAPER
    returning the new path immediately after the call) - but on some
    systems Explorer's actual on-screen desktop surface (the Progman /
    WorkerW windows) doesn't repaint until something else forces a
    redraw, e.g. a new window appearing. That produces exactly the "the
    setting changed but the screen doesn't update until I touch
    something" symptom. Explicitly invalidate those windows so the new
    bitmap actually gets painted immediately, instead of waiting for an
    unrelated redraw to reveal it."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    RDW_INVALIDATE = 0x0001
    RDW_ERASE = 0x0004
    RDW_ALLCHILDREN = 0x0080
    RDW_UPDATENOW = 0x0100
    flags = RDW_INVALIDATE | RDW_ERASE | RDW_ALLCHILDREN | RDW_UPDATENOW

    targets = []
    progman = user32.FindWindowW("Progman", None)
    if progman:
        targets.append(progman)

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum(hwnd, _lparam):
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, buf, 256)
        if buf.value == "WorkerW":
            targets.append(hwnd)
        return True

    try:
        user32.EnumWindows(_enum, 0)
        for hwnd in targets:
            user32.RedrawWindow(hwnd, None, None, flags)
    except OSError:
        pass  # best-effort - a missed repaint here just falls back to the old behavior


def _set_windows_wallpaper(image_path: str, span: bool = False) -> bool:
    """Windows: IDesktopWallpaper COM first (reliable repaint, native
    span), falling back to the legacy SystemParametersInfoW call (with
    the registry span style) if COM is unavailable. Windows 8+ accepts
    JPEG/PNG directly; older builds only take BMP, so convert and retry
    if the direct call is rejected."""
    import ctypes

    if span:
        image_path = _prepare_span_image(image_path)

    if _set_windows_wallpaper_com(image_path, span):
        _force_desktop_repaint()
        return True

    SPI_SETDESKWALLPAPER = 20
    SPIF_UPDATEINIFILE = 0x01
    SPIF_SENDCHANGE = 0x02

    _windows_apply_span_style(span)
    image_path = _spi_fresh_path(image_path)

    def _apply(path: str) -> bool:
        return bool(ctypes.windll.user32.SystemParametersInfoW(
            SPI_SETDESKWALLPAPER, 0, path,
            SPIF_UPDATEINIFILE | SPIF_SENDCHANGE))

    if _apply(image_path):
        _force_desktop_repaint()
        return True
    try:
        from PIL import Image
        bmp_path = str(Path(image_path).with_suffix(".bmp"))
        Image.open(image_path).convert("RGB").save(bmp_path, "BMP")
        if _apply(bmp_path):
            _force_desktop_repaint()
            return True
        return False
    except Exception:
        return False


def set_wallpaper(image_path: str | Path, desktop: str | None = None,
                  span: bool = False) -> bool:
    """`span=True` stretches the image across all monitors where the DE
    supports it (Windows, GNOME/Cinnamon). Other DEs ignore the flag and
    keep their single-image behavior."""
    image_path = str(Path(image_path).resolve())
    uri = f"file://{image_path}"
    desktop = desktop or detect_desktop()

    if desktop == "windows":
        return _set_windows_wallpaper(image_path, span=span)

    if desktop == "gnome":
        # Setting picture-options every time is cheap and self-healing:
        # "zoom" is the GNOME default, "spanned" stretches across monitors.
        _run(["gsettings", "set", "org.gnome.desktop.background",
              "picture-options", "spanned" if span else "zoom"])
        ok = _run(["gsettings", "set", "org.gnome.desktop.background",
                   "picture-uri", uri])
        # GNOME 42+ also has a separate dark-mode wallpaper key.
        _run(["gsettings", "set", "org.gnome.desktop.background",
              "picture-uri-dark", uri])
        return ok

    if desktop == "cinnamon":
        _run(["gsettings", "set", "org.cinnamon.desktop.background",
              "picture-options", "spanned" if span else "zoom"])
        return _run(["gsettings", "set", "org.cinnamon.desktop.background",
                     "picture-uri", uri])

    if desktop == "kde":
        # Plasma 6 ships a CLI helper for exactly this. Fall back to the
        # older qdbus scripting method for Plasma 5 if it's missing.
        if shutil.which("plasma-apply-wallpaperimage"):
            return _run(["plasma-apply-wallpaperimage", image_path])
        script = f'''
        var allDesktops = desktops();
        for (i = 0; i < allDesktops.length; i++) {{
            d = allDesktops[i];
            d.wallpaperPlugin = "org.kde.image";
            d.currentConfigGroup = ["Wallpaper", "org.kde.image", "General"];
            d.writeConfig("Image", "file://{image_path}");
        }}
        '''
        return _run(["qdbus", "org.kde.plasmashell", "/PlasmaShell",
                     "org.kde.PlasmaShell.evaluateScript", script])

    if desktop == "xfce":
        # XFCE stores this per-monitor/workspace property; setting the
        # common "last-image" property covers the typical single-image case.
        ok = True
        list_out = subprocess.run(
            ["xfconf-query", "-c", "xfce4-desktop", "-l"],
            capture_output=True, text=True,
        )
        props = [l for l in list_out.stdout.splitlines() if l.endswith("last-image")]
        for prop in props:
            ok &= _run(["xfconf-query", "-c", "xfce4-desktop", "-p", prop,
                        "-s", image_path])
        return ok

    if desktop == "mate":
        return _run(["gsettings", "set", "org.mate.background",
                     "picture-filename", image_path])

    if desktop == "sway":
        if shutil.which("swaybg"):
            subprocess.Popen(["pkill", "swaybg"])
            subprocess.Popen(["swaybg", "-i", image_path, "-m", "fill"])
            return True
        return False

    # Generic X11 fallback - works on most lightweight WMs (i3, bspwm, etc).
    if shutil.which("feh"):
        return _run(["feh", "--bg-fill", image_path])

    return False
