"""Windows' own firewall drops what comes in from other devices, without a
word if its notifications are off. This looks whether the port of the Remote
tab is open, and opens it when the user presses the button there: for this
program and that port only, on networks marked as private. Windows asks for
permission first. Elsewhere than on Windows there is nothing to do here."""
from __future__ import annotations

import ctypes
import re
import subprocess
import sys
import time

RULE = "EarthWall remote views"


def _program() -> str:
    """The program that really runs: a virtual environment's python.exe only
    starts the one it was made from."""
    name = ctypes.create_unicode_buffer(32768)
    ctypes.windll.kernel32.GetModuleFileNameW(None, name, len(name))
    return name.value


def is_open(port: int) -> bool | None:
    """None: can't tell. Takes about a tenth of a second."""
    if sys.platform != "win32":
        return None
    try:
        # (Its words are in the system's language; names, numbers and paths
        # aren't.)
        said = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule",
             f"name={RULE}", "verbose"], capture_output=True, timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    text = said.stdout.decode("mbcs", "replace")
    return bool(said.returncode == 0 and re.search(rf"\b{port}\b", text)
                and _program().lower() in text.lower())


def _command(port: int) -> str:
    netsh = "netsh advfirewall firewall"
    return (f'/c {netsh} delete rule name="{RULE}" & {netsh} add rule '
            f'name="{RULE}" dir=in action=allow protocol=TCP '
            f'localport={int(port)} program="{_program()}" '
            f'profile=private,domain')


def open_port(port: int) -> bool:
    """Waits for the user to answer Windows, so not for the window's thread."""
    # (0: without a window. Above 32: the user said yes.)
    if ctypes.windll.shell32.ShellExecuteW(
            None, "runas", "cmd.exe", _command(port), None, 0) <= 32:
        return False
    for _ in range(20):
        if is_open(port):
            return True
        time.sleep(0.5)
    return False
