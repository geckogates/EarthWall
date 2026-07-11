"""
Autostart-at-login support.

Linux: the XDG autostart standard - a .desktop file dropped in
~/.config/autostart/ is picked up by essentially every Linux desktop
environment (GNOME, KDE, XFCE, Cinnamon, MATE, etc.), without needing
systemd or DE-specific configuration.

Windows: a value under the per-user Run registry key
(HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run), the standard
no-installer way to launch a program at login.
"""
from __future__ import annotations

import sys
from pathlib import Path

_IS_WINDOWS = sys.platform == "win32"

AUTOSTART_DIR = Path.home() / ".config" / "autostart"
DESKTOP_FILE = AUTOSTART_DIR / "earthwall-gui.desktop"

_WIN_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_WIN_RUN_VALUE = "Earthwall"


def _launch_command() -> str:
    """Best-effort command to relaunch the GUI, using the same Python
    interpreter (and therefore the same venv) that's running right now."""
    python = sys.executable
    module_dir = Path(__file__).resolve().parent.parent
    return f'{python} -m earthwall.gui'


def _windows_launch_command() -> str:
    """Relaunch command for the Run registry key. Prefers pythonw.exe (no
    console window) and bootstraps sys.path itself, since a registry Run
    entry can't set PYTHONPATH or a working directory."""
    python = Path(sys.executable)
    pythonw = python.with_name("pythonw.exe")
    if pythonw.exists():
        python = pythonw
    module_dir = Path(__file__).resolve().parent.parent
    bootstrap = (f"import sys, runpy; sys.path.insert(0, r'{module_dir}'); "
                 f"runpy.run_module('earthwall.gui', run_name='__main__')")
    return f'"{python}" -c "{bootstrap}"'


def is_enabled() -> bool:
    if _IS_WINDOWS:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_KEY) as key:
                winreg.QueryValueEx(key, _WIN_RUN_VALUE)
            return True
        except OSError:
            return False
    return DESKTOP_FILE.exists()


def enable() -> None:
    if _IS_WINDOWS:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_KEY) as key:
            winreg.SetValueEx(key, _WIN_RUN_VALUE, 0, winreg.REG_SZ,
                              _windows_launch_command())
        return

    AUTOSTART_DIR.mkdir(parents=True, exist_ok=True)
    module_dir = Path(__file__).resolve().parent.parent
    content = f"""[Desktop Entry]
Type=Application
Name=Earthwall
Comment=Live real-time Earth wallpaper
Exec=env PYTHONPATH={module_dir} {_launch_command()}
Path={module_dir}
Icon={module_dir / "assets" / "icon.png"}
X-GNOME-Autostart-enabled=true
NoDisplay=false
Terminal=false
"""
    DESKTOP_FILE.write_text(content)


def disable() -> None:
    if _IS_WINDOWS:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, _WIN_RUN_VALUE)
        except OSError:
            pass  # value wasn't there - already disabled
        return

    if DESKTOP_FILE.exists():
        DESKTOP_FILE.unlink()


APPLICATIONS_DIR = Path.home() / ".local" / "share" / "applications"
APPLICATIONS_FILE = APPLICATIONS_DIR / "earthwall-gui.desktop"


def register_in_app_menu() -> None:
    """Adds Earthwall to the normal application launcher/menu (separate
    from the autostart-at-login setting). Safe to call every launch -
    it just overwrites the same file each time. No-op on Windows, where
    Start Menu entries would need a shortcut file instead."""
    if _IS_WINDOWS:
        return
    APPLICATIONS_DIR.mkdir(parents=True, exist_ok=True)
    module_dir = Path(__file__).resolve().parent.parent
    content = f"""[Desktop Entry]
Type=Application
Name=Earthwall
Comment=Live real-time Earth wallpaper
Exec=env PYTHONPATH={module_dir} {_launch_command()}
Path={module_dir}
Icon={module_dir / "assets" / "icon.png"}
Categories=Utility;
Terminal=false
"""
    APPLICATIONS_FILE.write_text(content)
