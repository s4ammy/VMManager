"""Console endpoints, key codes, and external viewer hand-off."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
import os
import grp
import pwd

import libvirt

from .connection import _with_conn
from .devices import _APPLIED_CONFIG
from .models import (
    DisplayHealth,
    DisplayRelayInfo,
    GraphicsInfo,
    LookingGlassInfo,
)
from .xmlutil import _editable_xml


DISPLAY_RELAY_PREFIX = "vmmanager-display-"
DISPLAY_CONTROL_NAME = "org.vmmanager.display.0"
DISPLAY_RELAY_DEFAULT_MB = 128
DISPLAY_RELAY_SIZES_MB = (64, 128, 256)
LOOKING_GLASS_PREFIX = "looking-glass"
LOOKING_GLASS_SIZES_MB = (32, 64, 128, 256, 512)


def _display_relay_name(uuid: str) -> str:
    """A stable, libvirt-safe name scoped to one domain."""

    compact = "".join(ch for ch in uuid.lower() if ch in "0123456789abcdef")
    if not compact:
        raise ValueError("The machine UUID is not valid")
    return DISPLAY_RELAY_PREFIX + compact[:16]


def _looking_glass_name(uuid: str) -> str:
    """Use a per-domain object so two Looking Glass VMs can run together."""

    compact = "".join(ch for ch in uuid.lower() if ch in "0123456789abcdef")
    if not compact:
        raise ValueError("The machine UUID is not valid")
    return f"{LOOKING_GLASS_PREFIX}-{compact[:16]}"


def svc_display_health(uuid: str) -> DisplayHealth:
    """What the machine's own definition does for its graphical console."""

    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        model = root.find("devices/video/model")
        accel = model.find("acceleration") if model is not None else None
        return DisplayHealth(
            graphics=tuple(
                g.get("type", "?") for g in root.findall("devices/graphics")
            ),
            video_model=(model.get("type") or "") if model is not None else "",
            accel3d=accel is not None and accel.get("accel3d") == "yes",
            spice_agent_channel=any(
                t.get("name") == "com.redhat.spice.0"
                for t in root.findall("devices/channel/target")
            ),
            tablet=any(
                i.get("type") == "tablet" for i in root.findall("devices/input")
            ),
            running=bool(dom.isActive()),
        )

    return _with_conn(go)

def svc_graphics_info(uuid: str) -> list[GraphicsInfo]:
    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        root = ET.fromstring(dom.XMLDesc(0))
        out: list[GraphicsInfo] = []
        for g in root.findall("devices/graphics"):
            host = g.get("listen") or ""
            socket = g.get("socket") or ""
            for listen in g.findall("listen"):
                if listen.get("type") == "socket":
                    socket = listen.get("socket") or socket
                elif listen.get("type") == "address":
                    host = listen.get("address") or host
            out.append(
                GraphicsInfo(
                    type=g.get("type", "?"),
                    host=host or "127.0.0.1",
                    port=int(g.get("port") or -1),
                    socket=socket,
                    has_password=bool(g.get("passwd")),
                    tls_port=int(g.get("tlsPort") or -1),
                )
            )
        return out

    return _with_conn(go)


_SIZE_UNITS = {
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "kib": 1024,
    "m": 1024 ** 2,
    "mb": 1024 ** 2,
    "mib": 1024 ** 2,
    "g": 1024 ** 3,
    "gb": 1024 ** 3,
    "gib": 1024 ** 3,
}


def display_relay_from_xml(xml: str) -> DisplayRelayInfo | None:
    """Find VMManager's relay without confusing it with Looking Glass."""

    root = ET.fromstring(xml)
    relay = next(
        (
            node for node in root.findall("devices/shmem")
            if (node.get("name") or "").startswith(DISPLAY_RELAY_PREFIX)
            and node.find("model") is not None
            and node.find("model").get("type") == "ivshmem-plain"
        ),
        None,
    )
    if relay is None:
        return None
    name = relay.get("name") or ""
    size_node = relay.find("size")
    try:
        amount = int((size_node.text or "0").strip()) if size_node is not None else 0
        unit = (size_node.get("unit") or "b").lower() if size_node is not None else "b"
        size = amount * _SIZE_UNITS[unit]
    except (KeyError, TypeError, ValueError):
        size = 0
    control = next(
        (
            channel.find("source").get("path") or ""
            for channel in root.findall("devices/channel")
            if channel.find("target") is not None
            and channel.find("target").get("name") == DISPLAY_CONTROL_NAME
            and channel.find("source") is not None
        ),
        "",
    )
    return DisplayRelayInfo(
        name=name,
        path=str(Path("/dev/shm") / name),
        size=size,
        control_path=control,
        control_name=DISPLAY_CONTROL_NAME,
    )


def looking_glass_from_xml(xml: str, running: bool = False) -> LookingGlassInfo:
    """Read official Looking Glass hardware without matching Smooth Console."""

    root = ET.fromstring(xml)
    shmem = next(
        (
            node for node in root.findall("devices/shmem")
            if (node.get("name") or "") == LOOKING_GLASS_PREFIX
            or (node.get("name") or "").startswith(LOOKING_GLASS_PREFIX + "-")
        ),
        None,
    )
    name = shmem.get("name", "") if shmem is not None else ""
    size = 0
    if shmem is not None:
        size_node = shmem.find("size")
        try:
            amount = int((size_node.text or "0").strip()) if size_node is not None else 0
            unit = (size_node.get("unit") or "b").lower() if size_node is not None else "b"
            size = amount * _SIZE_UNITS[unit]
        except (KeyError, TypeError, ValueError):
            size = 0

    graphics = next(
        (node for node in root.findall("devices/graphics") if node.get("type") == "spice"),
        None,
    )
    host = "127.0.0.1"
    port = -1
    socket = ""
    if graphics is not None:
        listen = graphics.find("listen")
        host = graphics.get("listen") or (
            listen.get("address") if listen is not None else ""
        ) or "127.0.0.1"
        socket = graphics.get("socket", "")
        try:
            port = int(graphics.get("port", "-1"))
        except ValueError:
            port = -1

    spice_channel = any(
        target.get("name") == "com.redhat.spice.0"
        for target in root.findall("devices/channel/target")
    )
    return LookingGlassInfo(
        configured=shmem is not None,
        running=running,
        name=name,
        path=str(Path("/dev/shm") / name) if name else "",
        size=size,
        spice_host=host,
        spice_port=port,
        spice_socket=socket,
        spice_channel=spice_channel,
    )


def svc_looking_glass_info(uuid: str) -> LookingGlassInfo:
    """Return persistent setup plus live paths and auto-assigned SPICE port."""

    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        running = bool(dom.isActive())
        persistent = looking_glass_from_xml(
            dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE), running=running
        )
        if not running:
            return persistent
        live = looking_glass_from_xml(dom.XMLDesc(0), running=True)
        if live.configured:
            return live
        return persistent

    return _with_conn(go)


def svc_set_looking_glass(
    uuid: str, enabled: bool, size_mb: int = 128, ensure_spice: bool = True
) -> str:
    """Configure Looking Glass hardware on exactly one powered-off domain.

    Existing SPICE/VNC/video devices are preserved. Disabling removes only the
    shared-memory object; SPICE may still be the machine's normal console.
    """

    if size_mb not in LOOKING_GLASS_SIZES_MB:
        allowed = ", ".join(str(size) for size in LOOKING_GLASS_SIZES_MB)
        raise ValueError(f"Looking Glass memory must be one of {allowed} MiB")

    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        if dom.isActive():
            raise RuntimeError(
                "Shut the machine down before changing Looking Glass hardware"
            )
        root = _editable_xml(dom)
        devices = root.find("devices")
        if devices is None:
            devices = ET.SubElement(root, "devices")

        existing_name = ""
        for node in list(devices.findall("shmem")):
            name = node.get("name") or ""
            if name == LOOKING_GLASS_PREFIX or name.startswith(LOOKING_GLASS_PREFIX + "-"):
                existing_name = existing_name or name
                devices.remove(node)

        if enabled:
            shmem = ET.SubElement(
                devices,
                "shmem",
                {"name": existing_name or _looking_glass_name(uuid)},
            )
            ET.SubElement(shmem, "model", {"type": "ivshmem-plain"})
            size = ET.SubElement(shmem, "size", {"unit": "M"})
            size.text = str(size_mb)

        if enabled and ensure_spice:
            spice = next(
                (g for g in devices.findall("graphics") if g.get("type") == "spice"),
                None,
            )
            if spice is None:
                spice = ET.SubElement(
                    devices,
                    "graphics",
                    {
                        "type": "spice",
                        "port": "-1",
                        "autoport": "yes",
                        "listen": "127.0.0.1",
                    },
                )
                ET.SubElement(
                    spice,
                    "listen",
                    {"type": "address", "address": "127.0.0.1"},
                )

            has_channel = any(
                target.get("name") == "com.redhat.spice.0"
                for target in devices.findall("channel/target")
            )
            if not has_channel:
                channel = ET.SubElement(devices, "channel", {"type": "spicevmc"})
                ET.SubElement(
                    channel,
                    "target",
                    {"type": "virtio", "name": "com.redhat.spice.0"},
                )

            has_tablet = any(
                node.get("type") == "tablet" for node in devices.findall("input")
            )
            if not has_tablet:
                ET.SubElement(devices, "input", {"type": "tablet", "bus": "usb"})

        conn.defineXML(ET.tostring(root, encoding="unicode"))
        if enabled:
            return (
                f"Looking Glass configured with {size_mb} MiB; "
                "start the VM to finish host and guest setup"
            )
        return "Looking Glass shared memory removed"

    return _with_conn(go)


def looking_glass_path_writable(info: LookingGlassInfo) -> bool:
    """Whether this user can map the live shared-memory object read/write."""

    if not info.running or not info.path:
        return False
    path = Path(info.path)
    try:
        return (
            path.is_file()
            and path.stat().st_size >= info.size > 0
            and os.access(path, os.R_OK | os.W_OK)
        )
    except OSError:
        return False


def svc_fix_looking_glass_access(uuid: str) -> str:
    """Persist access for this VM's mmap and repair the live object now."""

    info = svc_looking_glass_info(uuid)
    path = Path(info.path)
    if (
        not info.running
        or not info.configured
        or path.parent != Path("/dev/shm")
        or not path.name.startswith(LOOKING_GLASS_PREFIX)
    ):
        raise RuntimeError("the running VM has no safe Looking Glass memory path")
    user = pwd.getpwuid(os.getuid()).pw_name
    group = grp.getgrgid(path.stat().st_gid).gr_name
    safe = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
    if not user or any(ch not in safe for ch in user):
        raise RuntimeError("the desktop user name is not safe for tmpfiles")
    if not group or any(ch not in safe for ch in group):
        raise RuntimeError("the QEMU shared-memory group is not safe for tmpfiles")
    compact = "".join(ch for ch in uuid.lower() if ch in "0123456789abcdef")
    config = f"/etc/tmpfiles.d/vmmanager-looking-glass-{compact[:16]}.conf"
    from .elevate import install_root_file, run_root_script

    install_root_file(
        config,
        f"f {path} 0660 {user} {group} -\n",
        "0644",
    )
    run_root_script('systemd-tmpfiles --create "$1"', [config])
    if not looking_glass_path_writable(info):
        raise RuntimeError(f"{path} is still not writable by this user")
    return f"Looking Glass memory access enabled for {user} and saved for restarts"


def svc_remove_looking_glass_access(uuid: str, name: str) -> None:
    """Remove only VMManager's permission rule and stale mmap for one VM."""

    expected = {_looking_glass_name(uuid), LOOKING_GLASS_PREFIX}
    if name not in expected:
        raise ValueError("the Looking Glass shared-memory name is not safe")
    compact = "".join(ch for ch in uuid.lower() if ch in "0123456789abcdef")
    config = f"/etc/tmpfiles.d/vmmanager-looking-glass-{compact[:16]}.conf"
    path = str(Path("/dev/shm") / name)
    from .elevate import run_root_script

    run_root_script('rm -f -- "$1" "$2"', [config, path])


def svc_display_relay_config(uuid: str) -> DisplayRelayInfo | None:
    """The persistent relay definition, whether or not the VM is running."""

    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        return display_relay_from_xml(
            dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)
        )

    return _with_conn(go)


def svc_set_display_relay(
    uuid: str, enabled: bool, size_mb: int = DISPLAY_RELAY_DEFAULT_MB
) -> str:
    """Enable or remove VMManager's local IddCx/IVSHMEM console endpoint.

    This deliberately edits only the selected, powered-off domain and only
    nodes carrying VMManager's private names. Looking Glass, SPICE, VNC and
    unrelated virtio channels are left exactly as they were.
    """

    if size_mb not in DISPLAY_RELAY_SIZES_MB:
        allowed = ", ".join(str(size) for size in DISPLAY_RELAY_SIZES_MB)
        raise ValueError(f"Shared memory must be one of {allowed} MiB")

    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        if dom.isActive():
            raise RuntimeError(
                "Shut the machine down before changing Smooth Console hardware"
            )
        root = _editable_xml(dom)
        devices = root.find("devices")
        if devices is None:
            devices = ET.SubElement(root, "devices")

        for node in list(devices.findall("shmem")):
            if (node.get("name") or "").startswith(DISPLAY_RELAY_PREFIX):
                devices.remove(node)
        for channel in list(devices.findall("channel")):
            target = channel.find("target")
            if target is not None and target.get("name") == DISPLAY_CONTROL_NAME:
                devices.remove(channel)

        if enabled:
            shmem = ET.SubElement(
                devices, "shmem", {"name": _display_relay_name(uuid)}
            )
            ET.SubElement(shmem, "model", {"type": "ivshmem-plain"})
            size = ET.SubElement(shmem, "size", {"unit": "M"})
            size.text = str(size_mb)
            # No explicit <source path>: libvirt owns the host socket and the
            # viewer opens it via virDomainOpenChannel. This avoids fragile
            # filesystem permissions and remains scoped to this domain.
            channel = ET.SubElement(devices, "channel", {"type": "unix"})
            ET.SubElement(
                channel,
                "target",
                {"type": "virtio", "name": DISPLAY_CONTROL_NAME},
            )

        conn.defineXML(ET.tostring(root, encoding="unicode"))
        return "Smooth Console enabled for the next start" if enabled else (
            "Smooth Console removed"
        )

    return _with_conn(go)


def svc_display_relay_info(uuid: str) -> DisplayRelayInfo | None:
    """The running domain's host-local high-refresh display relay, if any."""

    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        if not dom.isActive():
            return None
        live = display_relay_from_xml(dom.XMLDesc(0))
        persistent = display_relay_from_xml(
            dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)
        )
        # An omitted source path is intentional: VMManager should use
        # virDomainOpenChannel instead of trying to access libvirt's generated,
        # private socket path. Preserve explicit paths on old/manual configs.
        if live is not None and persistent is not None and not persistent.control_path:
            live = replace(live, control_path="")
        return live

    return _with_conn(go)

def svc_add_display(uuid: str, gtype: str = "vnc") -> str:
    """Add a <graphics> device. libvirt refuses attachDeviceFlags for
    graphics, so edit the persistent XML and redefine."""

    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        root = _editable_xml(dom)
        devices = root.find("devices")
        if devices is None:
            raise RuntimeError("Domain has no <devices> element")
        if any(g.get("type") == gtype for g in devices.findall("graphics")):
            return "Already configured."
        ET.SubElement(
            devices, "graphics",
            {"type": gtype, "autoport": "yes", "listen": "127.0.0.1"},
        )
        conn.defineXML(ET.tostring(root, encoding="unicode"))
        return _APPLIED_CONFIG

    return _with_conn(go)

def svc_add_vnc_display(uuid: str) -> str:
    return svc_add_display(uuid, "vnc")

def svc_send_keys(uuid: str, keycodes: list[int]) -> None:
    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        dom.sendKey(libvirt.VIR_KEYCODE_SET_LINUX, 50, keycodes, len(keycodes), 0)

    _with_conn(go)
