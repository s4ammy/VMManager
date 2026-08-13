"""Console dialogs."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLineEdit,
    QLabel,
    QPushButton,
    QVBoxLayout,
)
from .base import SizedDialog, _buttons, _title


class VncPasswordDialog(SizedDialog):
    def __init__(self, parent) -> None:
        super().__init__(parent)
        self.setWindowTitle("VNC password")
        self.setMinimumWidth(380)
        box = QVBoxLayout(self)
        box.setContentsMargins(24, 22, 24, 20)
        box.setSpacing(10)
        box.addWidget(_title("This display wants a password"))
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        box.addWidget(self.password)
        box.addSpacing(6)
        box.addLayout(_buttons(self, "Connect"))


class LookingGlassSetupDialog(SizedDialog):
    """Readiness dashboard and the safe setup actions for one machine."""

    hardware_requested = Signal(int)
    client_requested = Signal()
    guest_requested = Signal()
    access_requested = Signal()
    primary_requested = Signal(bool)
    refresh_rate_requested = Signal(float)
    refresh_requested = Signal()

    def __init__(
        self,
        parent,
        vm_name: str,
        info,
        guest,
        client_path: str,
        writable: bool,
        stopped: bool,
        local: bool,
        host_refresh: float,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Looking Glass setup")
        self.setMinimumWidth(620)
        box = QVBoxLayout(self)
        box.setContentsMargins(24, 22, 24, 20)
        box.setSpacing(12)
        box.addWidget(_title(f"Looking Glass for {vm_name}"))

        note = QLabel(
            "The native Looking Glass client supplies the pixels and input. "
            "VMManager keeps its hardware, SPICE fallback, per-VM profile and "
            "guest installer together here. Other machines are not changed."
        )
        note.setWordWrap(True)
        note.setProperty("class", "Dim")
        box.addWidget(note)

        status = QFrame()
        status.setProperty("class", "Card")
        grid = QGridLayout(status)
        grid.setContentsMargins(14, 12, 14, 12)
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(7)
        rows = [
            (
                "VM hardware",
                "ready" if info.configured else "not configured",
                info.configured,
            ),
            (
                "SPICE input fallback",
                "ready" if info.input_ready else "missing",
                info.input_ready,
            ),
            (
                "Linux client",
                client_path or "not found",
                bool(client_path),
            ),
            (
                "Shared-memory access",
                (
                    "ready" if writable else
                    ("VM is stopped" if not info.running else "permission needed")
                ),
                writable or not info.running,
            ),
            (
                "Windows IDD + input",
                (
                    "ready" if guest and guest.display_ready and guest.input_ready
                    else "not detected" if guest and guest.checked
                    else "start the VM to check"
                ),
                bool(guest and guest.display_ready and guest.input_ready),
            ),
            (
                "IDD refresh",
                (
                    f"{guest.default_refresh:g} Hz" if guest and guest.default_refresh
                    else "not reported"
                ),
                bool(guest and guest.default_refresh),
            ),
        ]
        for row, (label, value, good) in enumerate(rows):
            key = QLabel(label.upper())
            key.setProperty("class", "FieldLabel")
            val = QLabel(("● " if good else "○ ") + value)
            val.setWordWrap(True)
            val.setProperty("class", "Success" if good else "Dim")
            grid.addWidget(key, row, 0)
            grid.addWidget(val, row, 1)
        box.addWidget(status)

        hardware_row = QHBoxLayout()
        self.size = QComboBox()
        for amount, label in (
            (32, "32 MiB · 1080p"),
            (64, "64 MiB · 1440p"),
            (128, "128 MiB · 4K"),
            (256, "256 MiB · high-rate 4K"),
        ):
            self.size.addItem(label, amount)
        current = self.size.findData(info.size // (1024 * 1024))
        self.size.setCurrentIndex(current if current >= 0 else 2)
        hardware_row.addWidget(self.size, 1)
        hardware = QPushButton("Configure VM hardware")
        hardware.setProperty("class", "PrimaryButton")
        hardware.setEnabled(stopped and local)
        hardware.setToolTip(
            "The VM must be shut down" if not stopped else
            "Local libvirt is required" if not local else
            "Add shared memory, SPICE input and a USB tablet"
        )
        hardware.clicked.connect(
            lambda: self.hardware_requested.emit(int(self.size.currentData()))
        )
        hardware_row.addWidget(hardware)
        box.addLayout(hardware_row)

        actions = QHBoxLayout()
        choose = QPushButton("Choose Linux client…")
        choose.setProperty("class", "GhostButton")
        choose.clicked.connect(self.client_requested)
        actions.addWidget(choose)
        install = QPushButton("Install Windows IDD…")
        install.setProperty("class", "GhostButton")
        install.setEnabled(info.running)
        install.clicked.connect(self.guest_requested)
        actions.addWidget(install)
        access = QPushButton("Fix memory access")
        access.setProperty("class", "GhostButton")
        access.setEnabled(info.running and bool(info.path) and not writable and local)
        access.clicked.connect(self.access_requested)
        actions.addWidget(access)
        actions.addStretch(1)
        box.addLayout(actions)

        display_actions = QHBoxLayout()
        primary = QPushButton("Make LG the primary/only Windows display")
        primary.setProperty("class", "GhostButton")
        primary.setEnabled(bool(info.running and guest and guest.display_ready))
        primary.setToolTip(
            "Uses Windows' logged-in console session; the normal VM display "
            "stays available as a recovery choice"
        )
        primary.clicked.connect(lambda: self.primary_requested.emit(True))
        display_actions.addWidget(primary)
        recover = QPushButton("Restore normal VM display")
        recover.setProperty("class", "GhostButton")
        recover.setEnabled(info.running)
        recover.clicked.connect(lambda: self.primary_requested.emit(False))
        display_actions.addWidget(recover)
        display_actions.addStretch(1)
        box.addLayout(display_actions)

        refresh_actions = QHBoxLayout()
        refresh = QPushButton(f"Match this monitor · {host_refresh:g} Hz")
        refresh.setProperty("class", "GhostButton")
        refresh.setEnabled(
            bool(info.running and guest and guest.installed and host_refresh >= 30)
        )
        refresh.setToolTip(
            "Sets the official IDD DefaultRefresh value. Restart Windows once "
            "after changing it."
        )
        refresh.clicked.connect(
            lambda: self.refresh_rate_requested.emit(host_refresh)
        )
        refresh_actions.addWidget(refresh)
        refresh_actions.addStretch(1)
        box.addLayout(refresh_actions)

        footer = QHBoxLayout()
        refresh = QPushButton("Refresh")
        refresh.setProperty("class", "GhostButton")
        refresh.clicked.connect(self.refresh_requested)
        footer.addWidget(refresh)
        footer.addStretch(1)
        close = QPushButton("Close")
        close.setProperty("class", "GhostButton")
        close.clicked.connect(self.accept)
        footer.addWidget(close)
        box.addLayout(footer)
