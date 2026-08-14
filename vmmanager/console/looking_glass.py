"""First-class Looking Glass client lifecycle and optional X11 embedding.

Looking Glass remains the renderer and input implementation.  VMManager owns
the per-domain profile, starts exactly one client, and can place its native X11
window inside the Console tab.  Foreign-window embedding is intentionally not
attempted on native Wayland: compositors do not expose a safe equivalent, so
the same profile opens as a normal Looking Glass window there.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import re
import shutil
from pathlib import Path

from PySide6.QtCore import (
    QEvent,
    QProcess,
    QProcessEnvironment,
    QSettings,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QWindow
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLabel,
    QStackedLayout,
    QVBoxLayout,
    QWidget,
)

from ..core.models import LookingGlassInfo


def _config_root() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "vmmanager" / "looking-glass"


def saved_client_path() -> str:
    return str(
        QSettings("vmmanager", "vmmanager").value("looking_glass/client_path", "")
        or ""
    )


def save_client_path(path: str) -> None:
    QSettings("vmmanager", "vmmanager").setValue("looking_glass/client_path", path)


def find_client(explicit: str = "") -> str:
    """Find a runnable client, preferring the user's deliberate selection."""

    candidates = [
        explicit,
        saved_client_path(),
        shutil.which("looking-glass-client") or "",
        str(Path.home() / ".local/bin/looking-glass-client"),
        "/usr/local/bin/looking-glass-client",
        "/usr/bin/looking-glass-client",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return str(Path(candidate).resolve())
    return ""


def profile_path(uuid: str, embedded: bool = False) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "", uuid) or "machine"
    suffix = "-embedded" if embedded else ""
    return _config_root() / f"{safe}{suffix}.ini"


def write_profile(
    uuid: str,
    vm_name: str,
    info: LookingGlassInfo,
    *,
    embedded: bool = False,
) -> Path:
    """Write a complete per-domain client profile and return its path."""

    title_name = " ".join(vm_name.replace("\r", " ").replace("\n", " ").split())
    spice_enabled = info.spice_port > 0 or bool(info.spice_socket)
    spice_host = info.spice_socket or info.spice_host or "127.0.0.1"
    spice_port = 0 if info.spice_socket else max(info.spice_port, 0)
    lines = [
        "[win]",
        f"title={title_name} — Looking Glass",
        "size=1920x1080",
        # A docked client can be only a few hundred pixels wide while the page
        # is settling.  Asking Windows to adopt that transient size also makes
        # the IDD persist it as ExtraMode, breaking the next full-size launch.
        "setGuestRes=no",
        "keepAspect=yes",
        "noScreensaver=yes",
        "showFPS=yes",
        "jitRender=no",
        f"borderless={'yes' if embedded else 'no'}",
        "",
        "[input]",
        "autoCapture=yes",
        "captureOnFocus=yes",
        "grabKeyboard=yes",
        "grabKeyboardOnFocus=yes",
        "releaseKeysOnFocusLoss=yes",
        "rawMouse=yes",
        "hideCursor=yes",
        "ignoreWindowsKeys=no",
        "",
        "[lgmp]",
        f"shmDevice={info.path}",
        "allowDMA=yes",
        "",
        "[spice]",
        f"enable={'yes' if spice_enabled else 'no'}",
        f"host={spice_host}",
        f"port={spice_port}",
        "input=yes",
        "clipboard=yes",
        "audio=no",
        "",
        "[egl]",
        "vsync=no",
        "doubleBuffer=no",
        "",
    ]
    target = profile_path(uuid, embedded)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".new")
    temporary.write_text("\n".join(lines), encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(target)
    return target


def client_command(
    uuid: str,
    vm_name: str,
    info: LookingGlassInfo,
    *,
    embedded: bool = False,
    executable: str = "",
) -> list[str]:
    client = find_client(executable)
    if not client:
        raise RuntimeError(
            "looking-glass-client was not found; choose it in Looking Glass setup"
        )
    if not info.configured or not info.path:
        raise RuntimeError("this machine has no Looking Glass shared-memory device")
    return [client, "-C", str(write_profile(uuid, vm_name, info, embedded=embedded))]


def _descendant_pids(root_pid: int) -> set[int]:
    parents: dict[int, int] = {}
    proc = Path("/proc")
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(errors="replace")
            after_name = stat.rsplit(") ", 1)[1].split()
            parents[int(entry.name)] = int(after_name[1])
        except (OSError, IndexError, ValueError):
            continue
    found = {root_pid}
    changed = True
    while changed:
        changed = False
        for pid, parent in parents.items():
            if parent in found and pid not in found:
                found.add(pid)
                changed = True
    return found


class _X11Windows:
    """Tiny _NET_CLIENT_LIST reader; avoids an xdotool runtime dependency."""

    _XA_CARDINAL = 6

    def __init__(self) -> None:
        library = ctypes.util.find_library("X11")
        if not library:
            raise RuntimeError("libX11 is unavailable")
        self.x11 = ctypes.CDLL(library)
        self.x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.x11.XOpenDisplay.restype = ctypes.c_void_p
        self.x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        self.x11.XDefaultRootWindow.restype = ctypes.c_ulong
        self.x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        self.x11.XInternAtom.restype = ctypes.c_ulong
        self.x11.XGetWindowProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_long,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte)),
        ]
        self.x11.XGetWindowProperty.restype = ctypes.c_int
        self.x11.XFree.argtypes = [ctypes.c_void_p]
        self.x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        self.display = self.x11.XOpenDisplay(None)
        if not self.display:
            raise RuntimeError("cannot open the X11 display")
        self.root = self.x11.XDefaultRootWindow(self.display)
        self.clients_atom = self.x11.XInternAtom(
            self.display, b"_NET_CLIENT_LIST", 0
        )
        self.pid_atom = self.x11.XInternAtom(self.display, b"_NET_WM_PID", 0)

    def close(self) -> None:
        if self.display:
            self.x11.XCloseDisplay(self.display)
            self.display = None

    def _property(self, window: int, atom: int, wanted_type: int = 0) -> list[int]:
        actual_type = ctypes.c_ulong()
        actual_format = ctypes.c_int()
        count = ctypes.c_ulong()
        remaining = ctypes.c_ulong()
        value = ctypes.POINTER(ctypes.c_ubyte)()
        status = self.x11.XGetWindowProperty(
            self.display,
            window,
            atom,
            0,
            4096,
            0,
            wanted_type,
            ctypes.byref(actual_type),
            ctypes.byref(actual_format),
            ctypes.byref(count),
            ctypes.byref(remaining),
            ctypes.byref(value),
        )
        if status != 0 or not value or actual_format.value != 32:
            if value:
                self.x11.XFree(value)
            return []
        try:
            longs = ctypes.cast(value, ctypes.POINTER(ctypes.c_ulong))
            return [int(longs[index]) for index in range(count.value)]
        finally:
            self.x11.XFree(value)

    def for_pid(self, pid: int) -> int:
        wanted = _descendant_pids(pid)
        for window in self._property(self.root, self.clients_atom):
            owner = self._property(window, self.pid_atom, self._XA_CARDINAL)
            if owner and owner[0] in wanted:
                return window
        return 0


class LookingGlassViewer(QWidget):
    """Native Looking Glass view with an embedded-X11 and pop-out lifecycle."""

    state_changed = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._uuid = ""
        self._vm_name = ""
        self._info = LookingGlassInfo()
        self._proc: QProcess | None = None
        self._foreign: QWindow | None = None
        self._container: QWidget | None = None
        self._x11: _X11Windows | None = None
        self._polls = 0
        self._last_output = ""
        self._popout: QProcess | None = None
        self._popout_output = ""
        self._resume_after_popout = False

        self._stack = QStackedLayout(self)
        self._stack.setContentsMargins(0, 0, 0, 0)
        self._landing = QFrame()
        self._landing.setObjectName("LookingGlassLanding")
        landing_box = QVBoxLayout(self._landing)
        landing_box.setContentsMargins(36, 36, 36, 36)
        landing_box.addStretch(2)
        brand = QLabel("LOOKING GLASS")
        brand.setProperty("class", "HeroTitle")
        brand.setAlignment(Qt.AlignmentFlag.AlignCenter)
        landing_box.addWidget(brand)
        self._status = QLabel("not connected")
        self._status.setObjectName("ConsoleHint")
        self._status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._status.setWordWrap(True)
        landing_box.addWidget(self._status)
        landing_box.addStretch(3)
        self._stack.addWidget(self._landing)

        self._embed_timer = QTimer(self)
        self._embed_timer.setInterval(100)
        self._embed_timer.timeout.connect(self._find_window)

    @property
    def active(self) -> bool:
        return self._proc is not None and self._proc.state() != QProcess.ProcessState.NotRunning

    @property
    def can_embed(self) -> bool:
        app = QApplication.instance()
        return bool(
            app is not None
            and app.platformName().startswith("xcb")
            and os.environ.get("DISPLAY")
            and ctypes.util.find_library("X11")
        )

    def configure(self, uuid: str, vm_name: str, info: LookingGlassInfo) -> None:
        self._uuid = uuid
        self._vm_name = vm_name
        self._info = info

    def open_embedded(self) -> None:
        self._resume_after_popout = False
        self._stop_popout()
        self._stop_embedded()
        try:
            command = client_command(
                self._uuid, self._vm_name, self._info, embedded=True
            )
        except Exception as exc:
            self._show(str(exc))
            self.state_changed.emit(f"error: {exc}")
            return
        if not self.can_embed:
            self._show(
                "Native Wayland does not permit embedding another app's window. "
                "Use Pop out Looking Glass; VMManager uses the same per-VM profile."
            )
            self.state_changed.emit("looking-glass: pop-out required on Wayland")
            return

        self._show("starting the native low-latency viewer…")
        proc = QProcess(self)
        proc.setProgram(command[0])
        proc.setArguments(command[1:])
        environment = QProcessEnvironment.systemEnvironment()
        environment.remove("WAYLAND_DISPLAY")
        proc.setProcessEnvironment(environment)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        proc.readyReadStandardOutput.connect(self._read_output)
        proc.finished.connect(self._process_finished)
        proc.errorOccurred.connect(
            lambda _error: self._show(proc.errorString() or "Looking Glass failed")
        )
        self._proc = proc
        proc.start()
        self._polls = 0
        try:
            self._x11 = _X11Windows()
        except RuntimeError as exc:
            self._show(str(exc))
            return
        self._embed_timer.start()
        self.state_changed.emit("looking-glass: starting")

    def pop_out(self) -> None:
        if (
            self._popout is not None
            and self._popout.state() != QProcess.ProcessState.NotRunning
        ):
            self._show("Looking Glass is already open in its own window")
            self.state_changed.emit("looking-glass: already popped out")
            return
        self._stop_embedded()
        try:
            command = client_command(
                self._uuid, self._vm_name, self._info, embedded=False
            )
        except Exception as exc:
            self._show(str(exc))
            self.state_changed.emit(f"error: {exc}")
            return
        proc = QProcess(self)
        proc.setProgram(command[0])
        proc.setArguments(command[1:])
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        proc.readyReadStandardOutput.connect(self._read_popout_output)
        proc.finished.connect(self._popout_finished)
        proc.errorOccurred.connect(self._popout_error)
        self._popout = proc
        self._popout_output = ""
        self._resume_after_popout = True
        proc.start()
        self._show("Looking Glass is open in its own window")
        self.state_changed.emit("looking-glass: popped out")

    def _read_popout_output(self) -> None:
        if self._popout is None:
            return
        text = bytes(self._popout.readAllStandardOutput()).decode(
            "utf-8", "replace"
        )
        if text:
            self._popout_output = (self._popout_output + text)[-8000:]

    def _popout_error(self, _error) -> None:
        proc = self._popout
        if proc is None:
            return
        message = proc.errorString() or "Looking Glass failed to start"
        self._show(message)
        self.state_changed.emit(f"error: {message}")

    def _popout_finished(self, code: int, _status) -> None:
        proc = self._popout
        if proc is None:
            return
        self._read_popout_output()
        self._popout = None
        proc.deleteLater()
        resume = self._resume_after_popout
        self._resume_after_popout = False
        if code:
            detail = self._popout_output.strip().splitlines()[-1:] or [
                f"client exited with status {code}"
            ]
            self._show(f"Looking Glass stopped: {detail[0]}")
            self.state_changed.emit(f"error: Looking Glass exited ({code})")
            return
        if resume and self.can_embed and self.isVisible():
            self._show("Looking Glass closed; returning to the docked view…")
            self.state_changed.emit("looking-glass: resuming")
            QTimer.singleShot(0, self.open_embedded)
            return
        self._show("Looking Glass closed")
        self.state_changed.emit("closed")

    def _read_output(self) -> None:
        if self._proc is None:
            return
        text = bytes(self._proc.readAllStandardOutput()).decode("utf-8", "replace")
        if text:
            self._last_output = (self._last_output + text)[-8000:]

    def _find_window(self) -> None:
        proc = self._proc
        if proc is None or proc.state() == QProcess.ProcessState.NotRunning:
            self._embed_timer.stop()
            return
        self._polls += 1
        window = self._x11.for_pid(int(proc.processId())) if self._x11 else 0
        if window:
            self._embed_timer.stop()
            self._foreign = QWindow.fromWinId(window)
            if self._foreign is None:
                self._show("Looking Glass started, but its window could not be embedded")
                return
            self._container = QWidget.createWindowContainer(self._foreign, self)
            self._container.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            self._container.installEventFilter(self)
            self._stack.addWidget(self._container)
            self._stack.setCurrentWidget(self._container)
            self._container.setFocus(Qt.FocusReason.OtherFocusReason)
            self._foreign.requestActivate()
            self.state_changed.emit(
                "Looking Glass connected · click to capture · "
                "Scroll Lock opens its release menu"
            )
            return
        if self._polls >= 80:
            self._embed_timer.stop()
            detail = self._last_output.strip().splitlines()[-1:] or [
                "the native window did not appear"
            ]
            self._show("Looking Glass could not be embedded: " + detail[0])
            self.state_changed.emit("error: Looking Glass window did not appear")

    def _process_finished(self, code: int, _status) -> None:
        if self._proc is None:
            return
        self._embed_timer.stop()
        if code and self._last_output:
            last = self._last_output.strip().splitlines()[-1]
            self._show(f"Looking Glass stopped: {last}")
            self.state_changed.emit(f"error: Looking Glass exited ({code})")
        else:
            self._show("Looking Glass closed")
            self.state_changed.emit("closed")
        self._proc.deleteLater()
        self._proc = None

    def _show(self, text: str) -> None:
        self._status.setText(text)
        self._stack.setCurrentWidget(self._landing)

    def eventFilter(self, watched, event) -> bool:
        if watched is self._container and event.type() in (
            QEvent.Type.FocusIn,
            QEvent.Type.MouseButtonPress,
        ):
            if self._foreign is not None:
                self._foreign.requestActivate()
        return super().eventFilter(watched, event)

    def _stop_embedded(self) -> None:
        self._embed_timer.stop()
        if self._x11 is not None:
            self._x11.close()
            self._x11 = None
        proc, self._proc = self._proc, None
        if proc is not None and proc.state() != QProcess.ProcessState.NotRunning:
            proc.blockSignals(True)
            proc.terminate()
            # A delayed kill never runs when this method is called during app
            # shutdown, leaving Qt to destroy a live QProcess. LG normally
            # exits immediately; cap the synchronous grace period so closing
            # a machine cannot hang the interface.
            if not proc.waitForFinished(500):
                proc.kill()
                proc.waitForFinished(500)
            proc.deleteLater()
        if self._container is not None:
            self._stack.removeWidget(self._container)
            self._container.deleteLater()
            self._container = None
        self._foreign = None
        self._stack.setCurrentWidget(self._landing)

    def _stop_popout(self) -> None:
        proc, self._popout = self._popout, None
        self._resume_after_popout = False
        if proc is not None and proc.state() != QProcess.ProcessState.NotRunning:
            proc.blockSignals(True)
            proc.terminate()
            if not proc.waitForFinished(500):
                proc.kill()
                proc.waitForFinished(500)
        if proc is not None:
            proc.deleteLater()

    def close_connection(self) -> None:
        self._resume_after_popout = False
        self._stop_popout()
        self._stop_embedded()
