"""The window's "Remote" tab: lets phones and other computers fetch views of
the Earth from this one (remote.py). Port, user name, password, and what to
type on the other side."""
from __future__ import annotations

import threading
import time

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtNetwork import QAbstractSocket, QNetworkInterface, QUdpSocket
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from . import firewall, remote as remote_module


def _note(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet("color:#888;")
    return label


def _addresses(port: int) -> list[tuple[str, str]]:
    """(link to this computer, name of the network connection), the main
    connection first."""
    probe = QUdpSocket()  # "connecting" one sends nothing
    probe.connectToHost("192.0.2.1", 9)
    probe.waitForConnected(200)
    main = probe.localAddress().toString()
    probe.close()
    found = []
    for card in QNetworkInterface.allInterfaces():
        name = card.humanReadableName()
        if (not card.flags() & QNetworkInterface.InterfaceFlag.IsRunning
                # inside this computer, for virtual machines
                or name.startswith(("vEthernet", "docker", "br-", "virbr", "veth"))):
            continue
        for entry in card.addressEntries():
            ip = entry.ip()
            if (ip.protocol() == QAbstractSocket.NetworkLayerProtocol.IPv4Protocol
                    and not ip.isLoopback() and not ip.isLinkLocal()):
                found.append((ip.toString() != main,
                              f"https://{ip.toString()}:{port}",
                              name))
    return [f[1:] for f in sorted(found, key=lambda f: f[0])]


class RemoteTab(QWidget):
    _firewall_seen = Signal(object)  # open, closed, or None: can't tell

    def __init__(self, wake, minutes):
        super().__init__()
        self.remote = remote_module.Remote(wake, minutes)
        self._config = remote_module.load_config()
        layout = QVBoxLayout(self)

        box = QGroupBox("Views for your phone and other devices")
        column = QVBoxLayout(box)
        column.addWidget(_note(
            "Your phone's wallpaper (EarthWall for Android) or a browser asks "
            "this computer for a view of the Earth as it looks now, in any "
            "size, and gets the finished picture. It only ever hands out "
            "those pictures."))
        self.on_check = QCheckBox("Let other devices fetch views")
        self.on_check.setChecked(bool(self._config["enabled"]))
        self.on_check.clicked.connect(self._on_switched)
        column.addWidget(self.on_check)

        form = QFormLayout()
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1024, 65535)
        self.port_spin.setGroupSeparatorShown(False)
        self.port_spin.setValue(int(self._config["port"]))
        form.addRow("Port:", self.port_spin)
        self.user_edit = QLineEdit(self._config["user"])
        self.user_edit.setMaxLength(60)
        form.addRow("User name:", self.user_edit)
        self.password_edit = QLineEdit()
        self.password_edit.setMaxLength(200)
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        make_btn = QPushButton("Make one up")
        make_btn.setToolTip("A password nobody can guess. It is shown, so that "
                            "you can type it on the other device.")
        make_btn.clicked.connect(self._make_password)
        self.show_check = QCheckBox("Show")
        self.show_check.toggled.connect(lambda on: self.password_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password))
        row = QHBoxLayout()
        row.addWidget(self.password_edit, stretch=1)
        row.addWidget(self.show_check)
        row.addWidget(make_btn)
        form.addRow("Password:", row)
        column.addLayout(form)

        row = QHBoxLayout()
        self.said = QLabel("")
        self.said.setWordWrap(True)
        row.addWidget(self.said, stretch=1)
        save_btn = QPushButton("Save && Turn On")
        save_btn.clicked.connect(self._save)
        row.addWidget(save_btn)
        column.addLayout(row)
        self.wall_row = QWidget()
        row = QHBoxLayout(self.wall_row)
        row.setContentsMargins(0, 0, 0, 0)
        self.wall_note = _note("")
        row.addWidget(self.wall_note, stretch=1)
        self.wall_btn = QPushButton("Open the Port")
        self.wall_btn.clicked.connect(lambda: self._firewall(True))
        row.addWidget(self.wall_btn)
        self.wall_row.hide()
        self._firewall_seen.connect(self._show_firewall)
        column.addWidget(self.wall_row)
        layout.addWidget(box)

        self.there_box = QGroupBox("On the other device")
        form = QFormLayout(self.there_box)
        self.links = QLabel("")
        self.links.setTextInteractionFlags(Qt.TextSelectableByMouse)
        row = QHBoxLayout()
        row.addWidget(self.links, stretch=1)
        copy_btn = QPushButton("Copy")
        copy_btn.clicked.connect(self._copy)
        row.addWidget(copy_btn, alignment=Qt.AlignTop)
        form.addRow("Address:", row)
        self.code = QLabel("")
        self.code.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form.addRow("This computer's code:", self.code)
        form.addRow(_note(
            "The phone app shows a code the first time. The same one as here: "
            "it is really talking to this computer. A browser warns the first "
            "time, because this computer made its https certificate itself."))
        form.addRow(_note(
            "From outside your home: through a VPN, or "
            "forward the port to this computer in your router and use your "
            "public address or domain name. The connection is encrypted. After "
            "5 wrong passwords an address is locked out for 15 minutes, twice "
            "as long every further time, up to a day."))
        self.last = _note("")
        form.addRow(self.last)
        layout.addWidget(self.there_box)
        layout.addStretch()

        self._start()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh)
        self._timer.start(2000)

    # ------------------------------------------------------------ switching
    def _say(self, text: str, bad: bool = False) -> None:
        self.said.setText(text)
        self.said.setStyleSheet("color:#d0605e;" if bad else "color:#888;")

    def _start(self) -> None:
        on = self.remote.start(self._config)
        if on:
            self._say(f"On, port {self.remote.port}.")
        else:
            self._say(self.remote.error or "Off.", bad=bool(self.remote.error))
        self.password_edit.setPlaceholderText(
            "saved; type a new one to change it" if self._config["hash"]
            else f"at least {remote_module.SHORTEST_PASSWORD} characters")
        self.there_box.setVisible(on)
        if on:
            self._links = _addresses(self.remote.port)
            self.links.setText("\n".join(
                f"{link}   ({name})" for link, name in self._links))
            self.code.setText(remote_module.key_code())
            self._firewall(False)
        else:
            self.wall_row.hide()
        self._refresh()

    def _firewall(self, change: bool) -> None:
        """Look whether Windows lets other devices in; or have it changed."""
        port = self.remote.port
        self.wall_btn.setEnabled(False)

        def work() -> None:
            seen = firewall.open_port(port) if change else firewall.is_open(port)
            try:
                self._firewall_seen.emit(seen)
            except RuntimeError:
                pass  # the window is gone
        threading.Thread(target=work, daemon=True).start()

    def _show_firewall(self, seen) -> None:
        self.wall_btn.setEnabled(True)
        self.wall_btn.setVisible(seen is False)
        self.wall_note.setText(
            "Windows' firewall lets other devices in on this port. If they "
            "still can't get through, another security program here probably "
            "blocks incoming connections: allow them there for this port."
            if seen else
            "Windows' firewall keeps other devices out until this port is "
            "opened, for this program only. Windows will ask you.")
        self.wall_row.setVisible(seen is not None and self.remote.port is not None)

    def _on_switched(self, on: bool) -> None:
        if on and not (self._config["user"] and self._config["hash"]):
            self.on_check.setChecked(False)
            self._say("Choose a user name and a password first.", bad=True)
            return
        self._config["enabled"] = on
        remote_module.save_config(self._config)
        self._start()

    def _make_password(self) -> None:
        self.password_edit.setText(remote_module.make_password())
        self.show_check.setChecked(True)
        self._say("Not saved yet. Write it down: later it can't be shown again.")

    def _save(self) -> None:
        user, password = self.user_edit.text().strip(), self.password_edit.text()
        if not user or ":" in user:
            self._say("The user name can't be empty or contain a colon.", bad=True)
            return
        if password or not self._config["hash"]:
            if len(password) < remote_module.SHORTEST_PASSWORD:
                self._say("The password needs at least "
                          f"{remote_module.SHORTEST_PASSWORD} characters.", bad=True)
                return
            remote_module.set_password(self._config, password)
        self._config.update(enabled=True, user=user, port=self.port_spin.value())
        remote_module.save_config(self._config)
        self.on_check.setChecked(True)
        self.password_edit.clear()
        self.show_check.setChecked(False)
        self._start()

    def shutdown(self) -> None:
        self._timer.stop()
        self.remote.stop()

    # ------------------------------------------------------------- what's up
    def _copy(self) -> None:
        if self._links:
            QApplication.clipboard().setText(self._links[0][0])

    def _refresh(self) -> None:
        remote = self.remote
        if remote.port is None or not self.isVisible():
            return
        text = "No device has asked for a view yet."
        if remote.last is not None:
            when, address, view = remote.last
            minutes = int((time.time() - when) / 60)
            text = (f"Last view: {view['w']} x {view['h']} for {address}, "
                    f"{f'{minutes} min ago' if minutes else 'just now'}.")
        if remote.door.wrong:
            text += (f" Wrong passwords since the start: {remote.door.wrong}, "
                     f"locked out now: {remote.door.locked_out()}.")
        if remote.error:
            text += f" Last problem: {remote.error}"
        if self.last.text() != text:
            self.last.setText(text)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._refresh()
