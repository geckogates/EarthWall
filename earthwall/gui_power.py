"""
Watches whether the display is on or off (Windows), so automatic
wallpaper renders can skip while the monitor sleeps and resume the moment
it wakes. Uses the real power-broadcast notification
(GUID_CONSOLE_DISPLAY_STATE via RegisterPowerSettingNotification) rather
than polling, delivered through a Qt native event filter - the wake
signal arrives within a second of the screen coming back.

On non-Windows platforms this is inert: `display_on` stays True.
"""
from __future__ import annotations

import sys

from PySide6.QtCore import QAbstractNativeEventFilter, QCoreApplication, QObject, Signal

WM_POWERBROADCAST = 0x0218
PBT_POWERSETTINGCHANGE = 0x8013
# Display state: 0 = off, 1 = on, 2 = dimmed.
GUID_CONSOLE_DISPLAY_STATE = "{6FE69556-704A-47A0-8F24-C28D936FDA47}"


class DisplayPowerWatcher(QObject, QAbstractNativeEventFilter):
    display_changed = Signal(bool)  # True = display on

    def __init__(self, parent=None):
        QObject.__init__(self, parent)
        QAbstractNativeEventFilter.__init__(self)
        self.display_on = True
        self._guid = None

    def register(self, hwnd: int) -> bool:
        """Subscribe the given window to display power notifications and
        start filtering its native messages. Returns False (harmlessly)
        off-Windows or if registration fails."""
        if sys.platform != "win32":
            return False
        try:
            import ctypes
            import ctypes.wintypes as wt

            class GUID(ctypes.Structure):
                _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD),
                            ("Data3", wt.WORD), ("Data4", ctypes.c_ubyte * 8)]

            guid = GUID()
            if ctypes.windll.ole32.CLSIDFromString(
                    GUID_CONSOLE_DISPLAY_STATE, ctypes.byref(guid)) != 0:
                return False
            DEVICE_NOTIFY_WINDOW_HANDLE = 0
            handle = ctypes.windll.user32.RegisterPowerSettingNotification(
                wt.HANDLE(hwnd), ctypes.byref(guid), DEVICE_NOTIFY_WINDOW_HANDLE)
            if not handle:
                return False
            self._guid = guid
            QCoreApplication.instance().installNativeEventFilter(self)
            return True
        except Exception:
            return False

    def nativeEventFilter(self, event_type, message):
        if event_type != b"windows_generic_MSG":
            return False, 0
        try:
            import ctypes
            import ctypes.wintypes as wt

            msg = wt.MSG.from_address(int(message))
            if (msg.message != WM_POWERBROADCAST
                    or msg.wParam != PBT_POWERSETTINGCHANGE or not msg.lParam):
                return False, 0

            class GUID(ctypes.Structure):
                _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD),
                            ("Data3", wt.WORD), ("Data4", ctypes.c_ubyte * 8)]

            class POWERBROADCAST_SETTING(ctypes.Structure):
                _fields_ = [("PowerSetting", GUID), ("DataLength", wt.DWORD),
                            ("Data", ctypes.c_ubyte * 4)]

            setting = POWERBROADCAST_SETTING.from_address(msg.lParam)
            if bytes(setting.PowerSetting) != bytes(self._guid):
                return False, 0
            on = setting.Data[0] != 0  # 1 = on, 2 = dimmed both count as on
            if on != self.display_on:
                self.display_on = on
                self.display_changed.emit(on)
        except Exception:
            pass
        return False, 0
