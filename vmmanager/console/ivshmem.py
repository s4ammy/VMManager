"""High-refresh local console frames transported through IVSHMEM.

The Windows IddCx producer publishes packed BGRA frames into a versioned,
triple-buffered shared-memory region.  This client maps that region read-only
and points QImage objects directly at the slots: polling and selecting a frame
does not copy its pixels through Python.

IVSHMEM is deliberately a local console backend.  A qemu+ssh libvirt URI needs
a network transport, while the backing file mapped here exists on the QEMU
host itself.
"""

from __future__ import annotations

import mmap
import queue
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QRect, QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QImage, QPainter
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtWidgets import QWidget

from .grab import InputGrab, grab_on_click, release_combo


MAGIC = b"VMMIDDC1"
VERSION = 1
HEADER_PAGE_SIZE = 4096
PIXEL_FORMAT_BGRA8 = 1
PRODUCER_RUNNING = 2

# Keep this exactly in sync with VMManagerFrameHeader in the Windows producer.
# The 64-bit publication sequence is naturally aligned at byte 72.
HEADER_STRUCT = struct.Struct("<8sIIQQ10I4Q")

INPUT_MAGIC = b"VMI1"
INPUT_VERSION = 1
INPUT_KEY = 1
INPUT_POINTER = 2
INPUT_BUTTON = 3
INPUT_WHEEL = 4
INPUT_RELEASE_ALL = 5
INPUT_PING = 6
INPUT_MODE = 7
INPUT_STRUCT = struct.Struct("<4sHH4i")


def pack_input_message(kind: int, a: int = 0, b: int = 0,
                       c: int = 0, d: int = 0) -> bytes:
    """One fixed-size, versioned host-to-guest input message."""

    return INPUT_STRUCT.pack(INPUT_MAGIC, INPUT_VERSION, kind, a, b, c, d)


def mode_for_view(
    width: int, height: int, current: tuple[int, int]
) -> tuple[int, int]:
    """Smallest common mode that stays crisp at the viewer's current size."""

    if width < 320 or height < 240:
        return current
    candidates = (
        (1280, 720),
        (1600, 900),
        (1920, 1080),
        (2560, 1440),
        (3840, 2160),
    )
    return next(
        (mode for mode in candidates if mode[0] >= width and mode[1] >= height),
        candidates[-1],
    )


class FrameProtocolError(ValueError):
    """The mapped region is not a usable VMManager display relay."""


@dataclass(frozen=True)
class FrameHeader:
    magic: bytes
    version: int
    header_size: int
    region_size: int
    generation: int
    width: int
    height: int
    stride: int
    pixel_format: int
    refresh_numerator: int
    refresh_denominator: int
    slot_count: int
    slot_size: int
    current_slot: int
    producer_state: int
    frame_sequence: int
    qpc: int
    qpc_frequency: int
    dropped_frames: int

    @property
    def refresh_rate(self) -> float:
        if self.refresh_denominator <= 0:
            return 0.0
        return self.refresh_numerator / self.refresh_denominator

    @property
    def frame_bytes(self) -> int:
        return self.stride * self.height

    def slot_offset(self, slot: int | None = None) -> int:
        index = self.current_slot if slot is None else slot
        return self.header_size + index * self.slot_size


@dataclass(frozen=True)
class RelayMetrics:
    """One viewer-side telemetry sample; no guest/host clock assumptions."""

    target_fps: float = 0.0
    acquired_fps: float = 0.0
    displayed_fps: float = 0.0
    host_skipped: int = 0
    guest_dropped: int = 0
    stale_ms: int = 0


def parse_header(buffer, mapped_size: int | None = None) -> FrameHeader:
    """Decode and bounds-check a producer header from a bytes-like object."""

    if len(buffer) < HEADER_STRUCT.size:
        raise FrameProtocolError("shared-memory header is truncated")
    header = FrameHeader(*HEADER_STRUCT.unpack_from(buffer))
    actual_size = len(buffer) if mapped_size is None else mapped_size

    if header.magic != MAGIC:
        raise FrameProtocolError("shared-memory magic does not match VMManager")
    if header.version != VERSION:
        raise FrameProtocolError(
            f"unsupported display relay version {header.version}"
        )
    if not HEADER_STRUCT.size <= header.header_size <= actual_size:
        raise FrameProtocolError("invalid shared-memory header size")
    if not header.header_size <= header.region_size <= actual_size:
        raise FrameProtocolError("declared shared-memory region is out of bounds")
    if not 0 < header.width <= 16384 or not 0 < header.height <= 16384:
        raise FrameProtocolError("invalid frame dimensions")
    if header.pixel_format != PIXEL_FORMAT_BGRA8:
        raise FrameProtocolError(
            f"unsupported frame pixel format {header.pixel_format}"
        )
    if header.stride < header.width * 4:
        raise FrameProtocolError("frame stride is shorter than a BGRA row")
    if not 2 <= header.slot_count <= 8:
        raise FrameProtocolError("invalid frame-slot count")
    if header.current_slot >= header.slot_count:
        raise FrameProtocolError("published frame slot is out of range")
    if header.slot_size < header.frame_bytes:
        raise FrameProtocolError("frame slot is smaller than the declared frame")
    end = header.header_size + header.slot_count * header.slot_size
    if end > header.region_size:
        raise FrameProtocolError("frame slots exceed the shared-memory region")
    return header


class FrameMapping:
    """A read-only mapping with stable per-slot views."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._file = self.path.open("rb", buffering=0)
        self._size = self.path.stat().st_size
        self._mmap = mmap.mmap(self._file.fileno(), 0, access=mmap.ACCESS_READ)

    @property
    def size(self) -> int:
        return self._size

    def header(self) -> FrameHeader:
        return parse_header(self._mmap, self._size)

    def slot_view(self, header: FrameHeader, slot: int) -> memoryview:
        if not 0 <= slot < header.slot_count:
            raise FrameProtocolError("frame slot is out of range")
        start = header.slot_offset(slot)
        return memoryview(self._mmap)[start : start + header.frame_bytes]

    def close(self) -> None:
        self._mmap.close()
        self._file.close()


class _LibvirtChannelThread(QThread):
    """Own a non-blocking libvirt stream without involving the GUI thread."""

    connection_changed = Signal(bool)

    def __init__(self, uri: str, uuid: str, name: str, packets: queue.Queue) -> None:
        super().__init__()
        self.uri = uri
        self.uuid = uuid
        self.name = name
        self.packets = packets
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        import libvirt

        while not self._stop.is_set():
            conn = stream = None
            connected = False
            try:
                conn = libvirt.open(self.uri)
                if conn is None:
                    raise RuntimeError("could not open libvirt connection")
                dom = conn.lookupByUUIDString(self.uuid)
                stream = conn.newStream(libvirt.VIR_STREAM_NONBLOCK)
                dom.openChannel(self.name, stream, 0)
                connected = True
                self.connection_changed.emit(True)
                next_ping = time.monotonic() + 1.0
                while not self._stop.is_set() or not self.packets.empty():
                    timeout = max(0.0, min(0.05, next_ping - time.monotonic()))
                    try:
                        packet = self.packets.get(timeout=timeout)
                    except queue.Empty:
                        if time.monotonic() < next_ping:
                            continue
                        packet = pack_input_message(INPUT_PING)
                        next_ping = time.monotonic() + 1.0
                    view = memoryview(packet)
                    while view and not self._stop.is_set():
                        sent = stream.send(bytes(view))
                        if sent == -2:  # VIR_STREAM_WOULD_BLOCK
                            self.msleep(2)
                            continue
                        if sent <= 0:
                            raise RuntimeError("guest input channel closed")
                        view = view[sent:]
            except Exception:  # noqa: BLE001 - retry is the recovery path
                pass
            finally:
                if connected:
                    self.connection_changed.emit(False)
                if stream is not None:
                    try:
                        stream.abort()
                    except Exception:  # noqa: BLE001 - already disconnected
                        pass
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001 - already disconnected
                        pass
            if not self._stop.is_set():
                self.msleep(500)


class InputChannel(QObject):
    """Tiny non-blocking writer for the relay's virtio-serial host socket."""

    connection_changed = Signal(bool)

    def __init__(self, parent) -> None:
        super().__init__(parent)
        self.socket = QLocalSocket(parent)
        self.path = ""
        self._stream: _LibvirtChannelThread | None = None
        self._stream_connected = False
        self._packets: queue.Queue[bytes] = queue.Queue(maxsize=256)
        self._retry = QTimer(parent)
        self._retry.setInterval(500)
        self._retry.timeout.connect(self._connect)
        self.socket.connected.connect(self._socket_connected)
        self.socket.disconnected.connect(self._retry_if_open)
        self.socket.errorOccurred.connect(lambda _error: self._retry_if_open())
        self._heartbeat = QTimer(parent)
        self._heartbeat.setInterval(1000)
        self._heartbeat.timeout.connect(lambda: self.send(INPUT_PING))

    @property
    def connected(self) -> bool:
        return self._stream_connected or (
            self.socket.state() == QLocalSocket.LocalSocketState.ConnectedState
        )

    def _socket_connected(self) -> None:
        self._retry.stop()
        self._heartbeat.start()
        self.connection_changed.emit(True)

    def open(self, path: str) -> None:
        self.close()
        self.path = path
        if path:
            self._connect()
            self._retry.start()

    def open_libvirt(self, uri: str, uuid: str, name: str) -> None:
        self.close()
        self.path = f"libvirt:{uuid}:{name}"
        self._stream = _LibvirtChannelThread(
            uri, uuid, name, self._packets
        )
        self._stream.connection_changed.connect(self._stream_state)
        self._stream.start()

    def _stream_state(self, connected: bool) -> None:
        self._stream_connected = connected
        if connected:
            self._heartbeat.start()
        else:
            self._heartbeat.stop()
        self.connection_changed.emit(connected)

    def _connect(self) -> None:
        if self.path and self.socket.state() == QLocalSocket.LocalSocketState.UnconnectedState:
            self.socket.connectToServer(self.path)

    def _retry_if_open(self) -> None:
        if self._stream is not None:
            return
        self._heartbeat.stop()
        self.connection_changed.emit(False)
        if self.path and not self._retry.isActive():
            self._retry.start()

    def close(self) -> None:
        was_connected = self.connected
        self._retry.stop()
        self._heartbeat.stop()
        self.path = ""
        if self._stream is not None:
            if self._stream_connected:
                try:
                    self._packets.put_nowait(pack_input_message(INPUT_RELEASE_ALL))
                except queue.Full:
                    pass
            self._stream.stop()
            self._stream.wait(1000)
            self._stream.deleteLater()
            self._stream = None
            self._stream_connected = False
        if self.socket.state() == QLocalSocket.LocalSocketState.ConnectedState:
            self.send(INPUT_RELEASE_ALL)
            self.socket.flush()
            self.socket.disconnectFromServer()
        else:
            self.socket.abort()
        while True:
            try:
                self._packets.get_nowait()
            except queue.Empty:
                break
        if was_connected:
            self.connection_changed.emit(False)

    def send(self, kind: int, a: int = 0, b: int = 0,
             c: int = 0, d: int = 0) -> bool:
        if not self.connected:
            return False
        packet = pack_input_message(kind, a, b, c, d)
        if self._stream_connected:
            try:
                self._packets.put_nowait(packet)
                return True
            except queue.Full:
                return False
        # Mouse motion is disposable. Never let an unresponsive guest turn
        # the UI thread into an unbounded input queue.
        if self.socket.bytesToWrite() > INPUT_STRUCT.size * 256:
            return False
        return self.socket.write(packet) == INPUT_STRUCT.size


class IvshmemClient(QWidget):
    """Mapped IVSHMEM display widget with VNC/SPICE-compatible small API."""

    state_changed = Signal(str)
    frame_changed = Signal(int)
    metrics_changed = Signal(object)
    grab_changed = Signal(bool)

    def __init__(self) -> None:
        super().__init__()
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self._mapping: FrameMapping | None = None
        self._generation = -1
        self._sequence = -1
        self._header: FrameHeader | None = None
        self._views: list[memoryview] = []
        self._images: list[QImage] = []
        self._image: QImage | None = None
        self._input_delegate = None
        self._control_path = ""
        self._input = InputChannel(self)
        self.grab = InputGrab(self)
        self.grab.changed.connect(self.grab_changed)
        self._held: dict[int, int] = {}
        self._buttons: set[int] = set()
        self._requested_mode: tuple[int, int, int, int] | None = None
        self._last_frame_at = 0.0
        self._metrics_at = 0.0
        self._acquired_in_window = 0
        self._displayed_in_window = 0
        self._host_skipped = 0
        self._last_painted_sequence = -1
        self._stalled = False
        self._input.connection_changed.connect(self._input_connection_changed)
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._poll)

    @property
    def active(self) -> bool:
        return self._mapping is not None and self._image is not None

    @property
    def header(self) -> FrameHeader | None:
        return self._header

    def open_path(self, path: str | Path) -> None:
        self.close_connection()
        self.state_changed.emit("connecting")
        now = time.monotonic()
        self._last_frame_at = now
        self._metrics_at = now
        try:
            self._mapping = FrameMapping(path)
            self._poll()
        except (OSError, FrameProtocolError) as exc:
            self.close_connection(emit=False)
            self.state_changed.emit(f"display relay unavailable: {exc}")
            return
        # Poll at twice the requested presentation cadence. Repaint happens
        # only when the producer publishes a new sequence.
        rate = self._header.refresh_rate if self._header else 60.0
        self._timer.start(max(1, round(500 / max(rate, 1.0))))

    def close_connection(self, emit: bool = True) -> None:
        was_open = self._mapping is not None
        self.release_input()
        self._input.close()
        self._timer.stop()
        self._image = None
        self._images.clear()
        self._views.clear()
        self._header = None
        self._generation = -1
        self._sequence = -1
        self._last_frame_at = 0.0
        self._metrics_at = 0.0
        self._acquired_in_window = 0
        self._displayed_in_window = 0
        self._host_skipped = 0
        self._last_painted_sequence = -1
        self._stalled = False
        if self._mapping is not None:
            try:
                self._mapping.close()
            finally:
                self._mapping = None
        self.update()
        if emit and was_open:
            self.state_changed.emit("closed")

    def current_image(self) -> QImage | None:
        return self._image

    def set_input_delegate(self, client) -> None:
        """Retain VNC/SPICE only for clipboard and recovery operations."""

        self._input_delegate = client

    def set_control_path(self, path: str) -> None:
        self._requested_mode = None
        self._control_path = path
        self._input.open(path)

    def set_control_endpoint(self, path: str, uuid: str, name: str) -> None:
        """Use an explicit legacy socket or libvirt's permission-safe stream."""

        self._requested_mode = None
        self._control_path = path or f"libvirt:{name}"
        if path:
            self._input.open(path)
            return
        from ..core.connection import current_uri

        self._input.open_libvirt(current_uri(), uuid, name)

    def _input_connection_changed(self, connected: bool) -> None:
        if connected:
            self._sync_host_mode()

    @property
    def input_connected(self) -> bool:
        return self._input.connected

    def _sync_host_mode(self) -> None:
        """Ask Windows for the closest advertised rate to this host screen."""

        if self._header is None or not self._input.connected:
            return
        screen = self.screen()
        if screen is None:
            return
        scale = max(1.0, self.devicePixelRatioF())
        desired = mode_for_view(
            round(self.width() * scale),
            round(self.height() * scale),
            (self._header.width, self._header.height),
        )
        request = (
            *desired,
            round(screen.refreshRate() * 1000),
            1,  # make the relay monitor the guest's primary desktop
        )
        if request == self._requested_mode:
            return
        if self._input.send(INPUT_MODE, *request):
            self._requested_mode = request

    def send_clipboard(self, text: str) -> None:
        if self._input_delegate is not None:
            self._input_delegate.send_clipboard(text)

    def type_text(self, text: str) -> None:
        if self._input_delegate is not None and hasattr(self._input_delegate, "type_text"):
            self._input_delegate.type_text(text)

    def take_input(self) -> None:
        if self.active:
            self.grab.take()

    def release_input(self) -> None:
        if self._held or self._buttons:
            self._input.send(INPUT_RELEASE_ALL)
        self._held.clear()
        self._buttons.clear()
        self.grab.release()

    def _scancode(self, event) -> int:
        from .spice import _EVDEV_TO_XT, _QTKEY_TO_XT

        native = event.nativeScanCode()
        if native >= 8:
            evdev = native - 8
            if evdev in _EVDEV_TO_XT:
                return _EVDEV_TO_XT[evdev]
            if evdev <= 88:
                return evdev
        return _QTKEY_TO_XT.get(event.key(), 0)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt override
        code = self._scancode(event)
        self._held[event.key()] = code
        if self.grab.held and release_combo() <= set(self._held):
            self.release_input()
            return
        if code and not event.isAutoRepeat():
            self._input.send(INPUT_KEY, code, 1)

    def keyReleaseEvent(self, event) -> None:  # noqa: N802 - Qt override
        code = self._held.pop(event.key(), None) or self._scancode(event)
        if code and not event.isAutoRepeat():
            self._input.send(INPUT_KEY, code, 0)

    def send_scancodes(self, codes: list[int]) -> None:
        for code in codes:
            self._input.send(INPUT_KEY, code, 1)
        for code in reversed(codes):
            self._input.send(INPUT_KEY, code, 0)

    def _input_position(self, position) -> tuple[int, int] | None:
        rect = self._display_rect()
        if not rect.contains(position.toPoint()) or rect.width() < 2 or rect.height() < 2:
            return None
        x = round((position.x() - rect.x()) * 65535 / (rect.width() - 1))
        y = round((position.y() - rect.y()) * 65535 / (rect.height() - 1))
        return max(0, min(65535, x)), max(0, min(65535, y))

    def _send_position(self, position) -> None:
        point = self._input_position(position)
        if point is not None:
            self._input.send(INPUT_POINTER, *point)

    _BUTTONS = {
        Qt.MouseButton.LeftButton: 1,
        Qt.MouseButton.MiddleButton: 2,
        Qt.MouseButton.RightButton: 3,
        Qt.MouseButton.BackButton: 4,
        Qt.MouseButton.ForwardButton: 5,
    }

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        if grab_on_click():
            self.take_input()
        self._send_position(event.position())
        button = self._BUTTONS.get(event.button())
        if button is not None:
            self._buttons.add(button)
            self._input.send(INPUT_BUTTON, button, 1)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._send_position(event.position())
        button = self._BUTTONS.get(event.button())
        if button is not None:
            self._buttons.discard(button)
            self._input.send(INPUT_BUTTON, button, 0)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._send_position(event.position())

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 - Qt override
        self.mousePressEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802 - Qt override
        delta = event.angleDelta()
        if delta.y():
            self._input.send(INPUT_WHEEL, delta.y(), 0)
        elif delta.x():
            self._input.send(INPUT_WHEEL, delta.x(), 1)

    def focusOutEvent(self, event) -> None:  # noqa: N802 - Qt override
        self.release_input()
        super().focusOutEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt override
        self.release_input()
        super().hideEvent(event)

    def focusNextPrevChild(self, _next: bool) -> bool:  # noqa: N802 - Qt override
        return False

    def _rebuild_images(self, header: FrameHeader) -> None:
        assert self._mapping is not None
        self._image = None
        self._images.clear()
        self._views.clear()
        for slot in range(header.slot_count):
            view = self._mapping.slot_view(header, slot)
            image = QImage(
                view,
                header.width,
                header.height,
                header.stride,
                QImage.Format.Format_ARGB32,
            )
            if image.isNull():
                raise FrameProtocolError("Qt rejected the mapped BGRA frame")
            self._views.append(view)  # QImage does not own the mapped bytes
            self._images.append(image)
        self._generation = header.generation
        self.updateGeometry()

    def _poll(self) -> None:
        if self._mapping is None:
            return
        try:
            header = self._mapping.header()
            now = time.monotonic()
            if header.producer_state != PRODUCER_RUNNING:
                self._check_stall(now)
                self._emit_metrics(now, header)
                return
            if header.generation != self._generation:
                self._rebuild_images(header)
                rate = header.refresh_rate or 60.0
                self._timer.setInterval(max(1, round(500 / rate)))
                self._requested_mode = None
                self._sync_host_mode()
            if header.frame_sequence == self._sequence:
                self._header = header
                self._check_stall(now)
                self._emit_metrics(now, header)
                return

            # Read the publication sequence again after selecting the slot.
            # If a new frame arrived during the read, use it on the next poll.
            image = self._images[header.current_slot]
            confirmed = self._mapping.header()
            if confirmed.frame_sequence != header.frame_sequence:
                return
            first_frame = self._sequence < 0
            if not first_frame and confirmed.frame_sequence > self._sequence + 1:
                self._host_skipped += confirmed.frame_sequence - self._sequence - 1
            self._header = confirmed
            self._sequence = confirmed.frame_sequence
            self._image = image
            self._last_frame_at = now
            self._acquired_in_window += 1
            self.frame_changed.emit(self._sequence)
            if first_frame or self._stalled:
                self._stalled = False
                self.state_changed.emit("connected")
            self._emit_metrics(now, confirmed)
            self.update()
        except (OSError, FrameProtocolError, ValueError) as exc:
            self._timer.stop()
            self.state_changed.emit(f"display relay error: {exc}")

    def _check_stall(self, now: float) -> None:
        if (
            not self._stalled
            and self._sequence >= 0
            and now - self._last_frame_at >= 2.0
        ):
            self._stalled = True
            self.state_changed.emit("display relay stalled")

    def _emit_metrics(self, now: float, header: FrameHeader) -> None:
        elapsed = now - self._metrics_at
        if elapsed < 1.0:
            return
        stale = max(0, round((now - self._last_frame_at) * 1000))
        metrics = RelayMetrics(
            target_fps=header.refresh_rate,
            acquired_fps=self._acquired_in_window / elapsed,
            displayed_fps=self._displayed_in_window / elapsed,
            host_skipped=self._host_skipped,
            guest_dropped=header.dropped_frames,
            stale_ms=stale,
        )
        self._metrics_at = now
        self._acquired_in_window = 0
        self._displayed_in_window = 0
        self.metrics_changed.emit(metrics)

    def sizeHint(self):  # noqa: N802 - Qt override
        if self._header is not None:
            return QSize(self._header.width, self._header.height)
        return QSize(640, 480)

    def event(self, event) -> bool:  # noqa: A003 - Qt override
        result = super().event(event)
        if event.type() == QEvent.Type.ScreenChangeInternal:
            self._requested_mode = None
            QTimer.singleShot(0, self._sync_host_mode)
        return result

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._requested_mode = None
        QTimer.singleShot(200, self._sync_host_mode)

    def _display_rect(self) -> QRect:
        if self._header is None:
            return QRect()
        iw, ih = self._header.width, self._header.height
        try:
            from ..pages.settings import console_scaling

            mode = console_scaling()
        except Exception:  # noqa: BLE001 - preferences are optional
            mode = "always"
        window = self.window()
        fullscreen = bool(window and window.isFullScreen())
        allow = mode == "always" or (mode == "fullscreen" and fullscreen)
        scale = min(self.width() / iw, self.height() / ih) if allow else 1.0
        width, height = max(1, int(iw * scale)), max(1, int(ih * scale))
        return QRect(
            (self.width() - width) // 2,
            (self.height() - height) // 2,
            width,
            height,
        )

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.black)
        if self._image is not None:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawImage(self._display_rect(), self._image)
            if self._sequence != self._last_painted_sequence:
                self._last_painted_sequence = self._sequence
                self._displayed_in_window += 1
        else:
            painter.setPen(Qt.GlobalColor.darkGray)
            painter.drawText(
                self.rect(),
                Qt.AlignmentFlag.AlignCenter,
                "waiting for shared-memory display",
            )
        painter.end()
