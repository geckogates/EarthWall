"""
Entry point for `python -m earthwall.gui`. Runs the app resident in the
system tray - closing the settings window just hides it, so the live
wallpaper updates keep running in the background. Use "Quit" from the
tray menu to actually exit.
"""
from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtGui import QActionGroup, QIcon
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from . import autostart
from .gui_main_window import MainWindow
from .gui_settings_window import SettingsWindow

ICON_PATH = Path(__file__).resolve().parent.parent / "assets" / "icon.png"
# Tray gets its own transparent variant when available - the desktop's tray
# often draws on tinted backgrounds where the rounded-square variant's
# opaque edges look boxed-in. Fall back to the main icon if the transparent
# one isn't shipped.
TRAY_ICON_PATH = Path(__file__).resolve().parent.parent / "assets" / "icon-tray.png"
if not TRAY_ICON_PATH.exists():
    TRAY_ICON_PATH = ICON_PATH


def _install_crash_logger() -> "Path":
    """Route otherwise-fatal uncaught exceptions to a log file and a
    dialog instead of letting the process vanish silently.

    Before this, an unhandled exception (e.g. from a paintEvent on
    Windows) would terminate the app with nothing on screen and nothing
    written anywhere, making 'it just crashes' impossible to diagnose.
    Now the traceback lands in earthwall_crash.log next to the settings
    file, and - if a QApplication exists - a message box shows the user
    what happened and where the log is."""
    import logging
    import traceback as _tb
    from .settings import CONFIG_DIR

    log_path = Path(CONFIG_DIR) / "earthwall_crash.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

    logging.basicConfig(
        filename=str(log_path),
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    def _hook(exc_type, exc_value, exc_tb):
        # Let Ctrl-C behave normally.
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        text = "".join(_tb.format_exception(exc_type, exc_value, exc_tb))
        logging.error("Uncaught exception:\n%s", text)
        sys.stderr.write(text)
        try:
            from PySide6.QtWidgets import QApplication, QMessageBox
            if QApplication.instance() is not None:
                box = QMessageBox()
                box.setIcon(QMessageBox.Critical)
                box.setWindowTitle("EarthWall error")
                box.setText("EarthWall hit an unexpected error.")
                box.setInformativeText(
                    f"Details were written to:\n{log_path}\n\n"
                    "The app will try to keep running.")
                box.setDetailedText(text)
                box.exec()
        except Exception:
            pass  # never let the crash handler itself crash

    sys.excepthook = _hook
    return log_path


def main() -> None:
    try:
        autostart.register_in_app_menu()
    except Exception:
        pass  # non-critical - worst case it's just missing from the app menu

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("EarthWall")

    icon = QIcon(str(ICON_PATH)) if ICON_PATH.exists() else app.style().standardIcon(
        app.style().StandardPixmap.SP_ComputerIcon
    )
    tray_icon = QIcon(str(TRAY_ICON_PATH)) if TRAY_ICON_PATH.exists() else icon

    # Two settings-window layouts: the fork's reorganized tabs (default)
    # or upstream's original window, chosen via settings["ui_layout"] or
    # forced for one launch with --classic.
    from . import settings as settings_module
    use_classic = ("--classic" in sys.argv
                   or settings_module.load_settings().get("ui_layout") == "classic")
    window = MainWindow() if use_classic else SettingsWindow()
    window.setWindowIcon(icon)

    tray = QSystemTrayIcon(tray_icon)
    tray.setToolTip("EarthWall - live Earth wallpaper")

    menu = QMenu()
    open_action = menu.addAction("Open Settings")
    open_action.triggered.connect(lambda: (window.show(), window.raise_(), window.activateWindow()))

    update_action = menu.addAction("Update Now")
    update_action.triggered.connect(window.trigger_update)

    pause_action = menu.addAction("Pause Auto-Update")
    pause_action.setCheckable(True)
    pause_action.setChecked(window.settings.get("paused", False))

    def _toggle_pause(checked: bool) -> None:
        window.pause_btn.setChecked(checked)

    pause_action.toggled.connect(_toggle_pause)
    window.pause_btn.toggled.connect(pause_action.setChecked)

    menu.addSeparator()

    # Fork-only: center the wallpaper tightly on one active storm's
    # track/cone/noodles (temporarily forcing hurricanes+noodles on),
    # restoring the previous view when stopped. Not offered under the
    # classic (upstream) layout, which has no tracking support at all.
    storm_menu = menu.addMenu("Track Storm")

    def _refresh_storm_menu() -> None:
        storm_menu.clear()
        if not isinstance(window, SettingsWindow):
            placeholder = storm_menu.addAction(
                "Only available with the fork settings layout")
            placeholder.setEnabled(False)
            return

        stop_action = storm_menu.addAction("Stop tracking")
        stop_action.setEnabled(window.currently_tracked_storm_id() is not None)
        stop_action.triggered.connect(lambda: window.stop_tracking())
        storm_menu.addSeparator()

        try:
            from . import hazards as hazards_module
            storms = hazards_module.get_hurricanes()
        except Exception:
            storms = []

        if not storms:
            placeholder = storm_menu.addAction("No active storms")
            placeholder.setEnabled(False)
            return

        # Exclusive: only one storm can be centered on at a time. Native
        # Qt exclusive-group semantics don't let a user un-check the
        # currently-checked entry by clicking it again (radio-button-
        # like), which is exactly why "Stop tracking" above exists as a
        # separate, always-clickable action.
        group = QActionGroup(storm_menu)
        group.setExclusive(True)
        tracked_id = window.currently_tracked_storm_id()
        for storm in storms:
            label = f"{storm.get('name', 'Unnamed')} ({storm.get('category', '?')})"
            action = storm_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(storm.get("id") == tracked_id)
            action.toggled.connect(
                lambda checked, s=storm: window.track_storm(s) if checked else None)
            group.addAction(action)

    storm_menu.aboutToShow.connect(_refresh_storm_menu)

    menu.addSeparator()

    def _relaunch() -> None:
        """Start a fresh EarthWall process (which re-imports all code
        from disk) and quit this one. Settings are already persisted on
        every change, so nothing is lost across the swap."""
        import subprocess
        window.shutdown()
        subprocess.Popen(
            [sys.executable, "-m", "earthwall.gui"],
            cwd=str(Path(__file__).resolve().parent.parent))
        app.quit()

    # Dev convenience: after editing the source, one click picks up the
    # changes - a plain relaunch, nothing clever, so it's always safe.
    restart_action = menu.addAction("Restart (reload code changes)")
    restart_action.triggered.connect(lambda: _relaunch())

    # Escape hatch between the two settings-window layouts. Lives in the
    # tray (not the window) so it's reachable from BOTH layouts - the
    # upstream window has no fork controls, so without this, switching to
    # the classic layout would be a one-way trip.
    switch_action = menu.addAction(
        "Switch to fork settings layout" if use_classic
        else "Switch to upstream settings layout")

    def _switch_layout() -> None:
        s = settings_module.load_settings()
        s["ui_layout"] = "fork" if use_classic else "classic"
        settings_module.save_settings(s)
        _relaunch()

    switch_action.triggered.connect(lambda: _switch_layout())

    quit_action = menu.addAction("Quit EarthWall")
    quit_action.triggered.connect(app.quit)

    tray.setContextMenu(menu)
    app.aboutToQuit.connect(window.shutdown)

    def _on_tray_activated(reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            if window.isVisible():
                window.hide()
            else:
                window.show()
                window.raise_()
                window.activateWindow()

    tray.activated.connect(_on_tray_activated)
    tray.show()

    # Respect the "start hidden in tray" preference: when set, we skip the
    # initial window.show() so the app boots quietly to the tray (typical
    # for a login-time autostart). A one-off balloon message points the
    # user at the tray icon so it isn't a mystery where the app went.
    if window.settings.get("start_in_tray", False):
        try:
            tray.showMessage(
                "EarthWall is running",
                "EarthWall started in the tray. Click the icon to open settings.",
                QSystemTrayIcon.MessageIcon.Information, 4000)
        except Exception:
            pass
    else:
        window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
