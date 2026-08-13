"""Value objects passed between the service layer and the UI."""

from __future__ import annotations

from dataclasses import dataclass, field

@dataclass(frozen=True)
class Usage:
    cpu_pct: float = 0.0
    mem_mb: float = 0.0
    disk_bps: float = 0.0
    net_bps: float = 0.0
    # The same two totals, broken out per device. Live only - the history
    # store keeps the aggregates, because "which disk is busy" is a
    # question about now and one row per device per tick is not worth the
    # thirty days of disk it would cost to answer it about last Tuesday.
    disks: tuple[tuple[str, float], ...] = ()
    nets: tuple[tuple[str, float], ...] = ()
    # False while the figure is the host's view of the qemu process rather
    # than the guest's own - true once the balloon driver inside is up.
    mem_from_guest: bool = False
    # One busy percentage per vCPU. The total is not their average: a guest
    # with one thread pinned flat out reads 100% on that core and 1/n
    # overall, and which of those you want depends on the question.
    vcpus: tuple[float, ...] = ()

@dataclass(frozen=True)
class DomainSnapshot:
    uuid: str
    name: str
    state: str
    vcpus: int
    memory_mb: int
    autostart: bool
    ip: str | None = None
    usage: Usage = field(default_factory=Usage)
    history: tuple[Usage, ...] = ()
    has_managed_save: bool = False
    is_template: bool = False
    tags: tuple[str, ...] = ()
    networks: tuple[str, ...] = ()
    os_key: str = ""  # resolved OS identity, for the icon and label
    os_icon_override: str = ""  # set when the user pinned it by hand
    disk_paths: tuple[str, ...] = ()  # this machine's own disk images

@dataclass(frozen=True)
class HostSnapshot:
    hostname: str
    hypervisor: str
    hypervisor_version: str
    cpus: int
    memory_mb: int
    running: int
    total: int
    cpu_pct: float = 0.0
    mem_used_mb: float = 0.0
    history: tuple[Usage, ...] = ()

def _fmt_version(v: int) -> str:
    return f"{v // 1_000_000}.{v % 1_000_000 // 1000}.{v % 1000}"

@dataclass(frozen=True)
class DiskInfo:
    dev: str
    bus: str
    source: str
    format: str
    device: str  # disk | cdrom | floppy
    cache: str = "default"
    readonly: bool = False
    shareable: bool = False
    serial: str = ""      # what the guest sees as the drive's serial number
    discard: str = ""     # unmap passes TRIM through to the host file

@dataclass(frozen=True)
class GraphicsDetail:
    """One <graphics> device, in full.

    `ident` is how the hardware bay names it - the port, or the address it
    listens on when the port is left to libvirt. See display_ident().
    """

    type: str            # vnc | spice | egl-headless | …
    ident: str
    listen_type: str = "address"   # address | socket | none
    address: str = ""
    port: int = -1
    autoport: bool = True
    password: str = ""
    gl: bool = False     # SPICE local rendering through the host GPU
    socket: str = ""


@dataclass(frozen=True)
class NicInfo:
    mac: str
    source: str
    model: str
    filter: str = ""  # nwfilter name from <filterref>, "" when none
    link_up: bool = True  # <link state='down'/> is a cable pulled out

@dataclass(frozen=True)
class MdevType:
    parent: str    # PCI address of the card offering it
    type_id: str   # e.g. nvidia-63, i915-GVTg_V5_4
    name: str      # the driver's human name for it
    api: str       # device_api - vfio-pci for everything assignable
    available: int  # instances that can still be created

@dataclass(frozen=True)
class MdevInfo:
    uuid: str
    parent: str
    type_id: str
    attached_to: str | None = None

@dataclass(frozen=True)
class SriovPf:
    address: str
    interface: str  # netdev name when it is a NIC, "" otherwise
    numvfs: int
    totalvfs: int
    vfs: tuple[str, ...] = ()

@dataclass(frozen=True)
class NwFilterInfo:
    name: str
    uuid: str
    chain: str
    rules: int  # how many of its own <rule> elements
    refs: tuple[str, ...] = ()  # filters it includes by reference

@dataclass(frozen=True)
class HostdevInfo:
    kind: str  # usb | pci | mdev
    ident: str  # usb: "vvvv:pppp", pci: "0000:03:00.0", mdev: a uuid
    # Read for the options dialog; out of the comparison because callers
    # match devices on kind and ident alone.
    rom_file: str = field(default="", compare=False)
    rom_bar: bool = field(default=True, compare=False)
    # usb only: what libvirt does when the device is not plugged in at start
    startup_policy: str = field(default="mandatory", compare=False)

@dataclass(frozen=True)
class FsShareInfo:
    tag: str
    source: str
    driver: str  # virtiofs | 9p

@dataclass(frozen=True)
class Hardware:
    machine: str
    firmware: str
    cpu_mode: str
    vcpus: int
    memory_mb: int
    max_memory_mb: int
    disks: tuple[DiskInfo, ...]
    nics: tuple[NicInfo, ...]
    hostdevs: tuple[HostdevInfo, ...]
    filesystems: tuple[FsShareInfo, ...]
    graphics: tuple[GraphicsDetail, ...]
    video: str
    boot: tuple[str, ...]  # os-level boot devs, or per-device entries
    topology: tuple[int, int, int] | None = None  # sockets, cores, threads
    sounds: tuple[str, ...] = ()
    inputs: tuple[tuple[str, str], ...] = ()  # (type, bus)
    title: str = ""
    description: str = ""
    boot_menu: bool = False
    video_accel3d: bool = False
    watchdog: tuple[str, str] | None = None  # (model, action)
    redirdevs: int = 0  # USB redirection channels
    vsock: str = ""  # cid, or "auto"
    panic: str = ""  # model
    smartcard: str = ""  # mode
    audio: str = ""  # backend type
    memory_devices: tuple[int, ...] = ()  # DIMM sizes in MiB
    controllers: tuple[tuple[str, int, str], ...] = ()
    # "" when absent, else the model: a TPM is what Windows 11 checks for and
    # an RNG is what stops a fresh guest blocking on entropy.
    tpm: str = ""
    tpm_version: str = ""
    rng: str = ""          # the backend, e.g. /dev/urandom
    rng_model: str = ""  # (type, index, model)
    # What the machine is, rather than what it has. Read-only, for the
    # overview: the things you need when reporting a problem or matching a
    # definition against a host.
    uuid: str = ""
    hypervisor: str = ""   # the domain's type: kvm, qemu, xen…
    arch: str = ""
    emulator: str = ""     # the qemu binary libvirt will run
    shared_memory: bool = False  # <memoryBacking><access mode='shared'/>

@dataclass(frozen=True)
class SnapshotInfo:
    name: str
    description: str
    created: int
    state: str
    parent: str | None
    current: bool
    external: bool = False

@dataclass(frozen=True)
class VolumeInfo:
    name: str
    path: str
    capacity: int
    allocation: int
    format: str

@dataclass(frozen=True)
class PoolInfo:
    name: str
    active: bool
    autostart: bool
    capacity: int
    allocation: int
    available: int
    path: str
    volumes: tuple[VolumeInfo, ...]

@dataclass(frozen=True)
class LeaseInfo:
    ip: str
    mac: str
    hostname: str
    expires: int

@dataclass(frozen=True)
class NetworkInfo:
    name: str
    active: bool
    autostart: bool
    persistent: bool
    bridge: str
    mode: str
    leases: tuple[LeaseInfo, ...]

@dataclass(frozen=True)
class CloudInit:
    hostname: str
    user: str
    password: str
    ssh_key: str
    packages: tuple[str, ...] = ()

@dataclass(frozen=True)
class CreateSpec:
    name: str
    vcpus: int
    memory_mb: int
    network: str
    uefi: bool = True
    tpm: bool = False
    pool: str = "default"
    disk_gb: float = 40.0
    import_path: str | None = None  # use this image instead of a new volume
    iso_path: str | None = None
    osinfo_id: str = ""
    cloudinit: CloudInit | None = None
    unattend: object | None = None  # Unattend, for a Windows install
    # network install: a distro install tree (http/ftp/nfs). Handed to
    # virt-install, which fetches the kernel and initrd out of it for us.
    location_url: str = ""
    osinfo_short_id: str = ""  # virt-install --osinfo, required for a URL install
    kernel_args: str = ""  # extra <cmdline>, e.g. "console=ttyS0 inst.ks=..."
    # direct kernel boot: run these instead of the firmware's boot order
    kernel_path: str = ""
    initrd_path: str = ""

@dataclass(frozen=True)
class HostDevice:
    kind: str  # usb | pci
    ident: str
    label: str

@dataclass(frozen=True)
class GraphicsInfo:
    type: str  # vnc | spice | …
    host: str
    port: int
    socket: str
    has_password: bool
    tls_port: int = -1  # SPICE's separate TLS port; -1 when none

@dataclass(frozen=True)
class DisplayRelayInfo:
    """One local VMManager IddCx/IVSHMEM graphical-console endpoint."""

    name: str
    path: str
    size: int
    control_path: str = ""
    control_name: str = "org.vmmanager.display.0"


@dataclass(frozen=True)
class LookingGlassInfo:
    """The host-side pieces of one domain's Looking Glass connection."""

    configured: bool = False
    running: bool = False
    name: str = ""
    path: str = ""
    size: int = 0
    spice_host: str = "127.0.0.1"
    spice_port: int = -1
    spice_socket: str = ""
    spice_channel: bool = False

    @property
    def input_ready(self) -> bool:
        # An inactive auto-port is assigned only when QEMU starts.  The
        # channel is therefore enough to call the persistent definition
        # ready; a running machine must also expose its live endpoint.
        return self.spice_channel and (
            not self.running or self.spice_port > 0 or bool(self.spice_socket)
        )

    def problems(self) -> tuple[str, ...]:
        problems: list[str] = []
        if not self.configured:
            problems.append("Looking Glass shared memory is not configured")
        if not self.spice_channel:
            problems.append("the SPICE agent/input channel is missing")
        if self.running and self.spice_port <= 0 and not self.spice_socket:
            problems.append("the running VM has no connectable SPICE input endpoint")
        return tuple(problems)


@dataclass(frozen=True)
class LookingGlassGuestInfo:
    """What the Windows guest reports about its IDD and virtual HID."""

    checked: bool = False
    installed: bool = False
    display_ready: bool = False
    input_ready: bool = False
    default_refresh: float = 0.0
    detail: str = ""


@dataclass(frozen=True)
class DisplayHealth:
    """Why the graphical console is as good, or as bad, as it is.

    A guest cannot draw efficiently through a display device that has no driver
    to drive: a plain VGA adapter is a framebuffer the guest repaints wholesale,
    so every frame is a full-screen update however good the connection is, and
    there is no mode to set, so nothing can resize it. Installing drivers in the
    guest - virtio-win, say - changes nothing on its own if the device they are
    drivers for is not the one the machine has.

    This is the machine's side of that, read from its definition.
    """

    graphics: tuple[str, ...] = ()  # display types: vnc, spice
    video_model: str = ""  # vga | qxl | virtio | bochs | …
    accel3d: bool = False
    spice_agent_channel: bool = False
    tablet: bool = False
    running: bool = False

    # Devices the guest can drive properly: dirty rectangles instead of
    # full-screen repaints, and a resolution that can be retargeted.
    SMART_VIDEO = ("virtio", "qxl")

    @property
    def smart_video(self) -> bool:
        return self.video_model in self.SMART_VIDEO

    @property
    def best_video(self) -> str:
        """What this machine's display should be using.

        QXL where SPICE is in play - it is the one with a signed Windows driver
        in virtio-win and it carries the agent's resize - virtio-gpu otherwise.
        """
        return "qxl" if "spice" in self.graphics else "virtio"

    def problems(self) -> list[tuple[str, str, str]]:
        """(key, what, why) for everything holding the console back."""
        out: list[tuple[str, str, str]] = []
        if not self.graphics:
            return out  # no display at all: a different conversation
        if not self.smart_video:
            out.append((
                "video",
                f"The display device is {self.video_model or 'unset'}, not "
                f"{self.best_video}",
                "A VGA-class adapter has no accelerated driver to install, so "
                "the guest repaints the whole screen for every change and its "
                "resolution cannot be set from here. This is usually the whole "
                "answer to a console that feels slow after installing drivers.",
            ))
        if "spice" not in self.graphics:
            out.append((
                "spice",
                "No SPICE display, so no shared clipboard",
                "Copying between host and guest, and resizing the guest to "
                "the window, are carried by the SPICE agent. A VNC display "
                "has no way to do either, whatever is installed inside - "
                "which is the answer to a clipboard that does nothing after "
                "the guest tools went in. Adding a SPICE display and its "
                "agent channel turns both on.",
            ))
        if "spice" in self.graphics and not self.spice_agent_channel:
            out.append((
                "agent",
                "No SPICE agent channel",
                "The virtio-serial port spice-vdagent talks over. Without it "
                "there is no shared clipboard and no resizing the guest to the "
                "window, whatever is installed inside.",
            ))
        if not self.tablet:
            out.append((
                "tablet",
                "No tablet device",
                "Gives the console an absolute pointer. Without one the guest "
                "gets relative motion, so the pointer has to be captured and "
                "the two cursors drift apart.",
            ))
        return out

@dataclass(frozen=True)
class NetworkDef:
    name: str
    mode: str  # nat | isolated | bridge
    subnet: str
    dhcp_start: str
    dhcp_end: str
    bridge_dev: str

@dataclass(frozen=True)
class CheckpointInfo:
    name: str
    created: int
    parent: str | None
    disks: tuple[str, ...]

@dataclass(frozen=True)
class IommuDevice:
    address: str  # 0000:03:00.0
    group: int
    label: str
    driver: str
    is_bridge: bool
    attached_to: str | None  # domain name currently using it
    sriov: str = ""  # "PF, 4 of 64 VFs enabled" / "VF of 0000:05:00.0"

@dataclass(frozen=True)
class IommuReport:
    enabled: bool
    devices: tuple[IommuDevice, ...]

    def group_members(self, group: int) -> tuple[IommuDevice, ...]:
        return tuple(d for d in self.devices if d.group == group)

@dataclass(frozen=True)
class OrphanVolume:
    pool: str
    name: str
    path: str
    capacity: int

@dataclass(frozen=True)
class CompactCandidate:
    pool: str
    name: str
    path: str
    capacity: int
    allocation: int  # bytes the image occupies now
    needed: int  # bytes its referenced data needs (lower bound)
    in_use_by: str | None  # domain name, if any
    running: bool  # that domain is up, so compaction must wait

    @property
    def slack(self) -> int:
        """Space a rewrite is *certain* to reclaim.

        A lower bound only. qemu-img cannot tell that an allocated cluster
        holds nothing but zeros (that needs reading the data), so an image
        whose freed blocks were overwritten rather than discarded often
        shrinks far more than this. The UI says as much, and the actual
        saving is reported once the rewrite finishes.
        """
        return max(0, self.allocation - self.needed)

@dataclass(frozen=True)
class BackingIndex:
    """What every volume is layered on, and how big it is.

    A linked clone is a qcow2 overlay whose backing file is its template's
    image. libvirt records that chain in the volume XML, not the domain XML.
    """

    backing_of: dict[str, str]  # overlay path -> the image beneath it
    capacity_of: dict[str, int]  # virtual size
    allocation_of: dict[str, int]  # what it actually occupies

    def clones_of(self, disk_paths) -> list[str]:
        """Overlay paths layered directly on any of these images."""
        wanted = set(disk_paths)
        return [
            path for path, parent in self.backing_of.items() if parent in wanted
        ]


@dataclass(frozen=True)
class DomainDisk:
    dev: str
    path: str
    capacity_gb: float
    # Volumes layered on this one - linked clones of it. Deleting a disk
    # something else is built on breaks every one of them, so the delete
    # dialog says so and the service refuses.
    dependents: int = 0
