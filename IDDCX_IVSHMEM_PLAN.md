# IddCx + IVSHMEM same-console display

## Decision

Proceed. The `builder` VM has demonstrated the three risky parts independently and together:

- A Windows user-mode process can map the VM's dedicated 64 MiB IVSHMEM device and the Linux host sees its writes in `/dev/shm/vmmanager-display-builder`.
- A test-signed IddCx driver can create a same-console Windows display at 1920x1080, 120 Hz without GPU passthrough.
- IddCx delivers real `DXGI_FORMAT_B8G8R8A8_UNORM` desktop textures to the driver using only Microsoft Basic Render Driver adapters. During the validation animation, 300 frames were acquired in 3.983 seconds and sampled pixel hashes changed. The observed 75.31 fps was the WinForms stimulus limit; the Windows target remained at 120 Hz.

This is a viable raw-frame prototype. It is not yet a production remote-display stack.

## Prototype status — 13 August 2026

The same-console prototype is now integrated into VMManager's graphical
Console tab and proven end to end on `builder`:

- the Console tab auto-detects the dedicated relay, wraps all three frame slots
  directly in `QImage`, and keeps VNC/SPICE connected in the background for
  clipboard and recovery;
- keyboard, absolute pointer, buttons, and wheel use the dedicated
  virtio-serial channel, with release-on-focus-loss and bounded host queues;
- host-screen refresh is sent in millihertz and Windows chooses the nearest
  advertised IddCx mode; the 143.912 Hz host display selected and published
  1920x1080@144 successfully;
- the helper uses Windows display-config topology to make the IddCx head the
  primary display at `(0,0)` while retaining the VirtIO head for recovery;
- on Wayland, VMManager now defaults to XWayland so clicking the console gets
  a genuine system keyboard grab: Alt+Tab, Super/Windows and application
  shortcuts go to the guest until the configured release chord;
- a five-second animation run produced 413 new frames (82.59 fps from the
  WinForms/WARP stimulus), with no relay drops, while the viewer remained at
  the 144 Hz presentation mode;
- Windows acceptance logging confirmed the pointer landed in the center of the
  IddCx monitor and received left-button and `A` key down/up events.

The product path is now implemented: automatic per-domain provisioning, a
reproducible installer/upgrade/rollback package, live transport telemetry,
adaptive resolution/refresh, heartbeat recovery and KMDF VHF input have all
been exercised on `builder`. Remaining release gates are broad one-hour mode
soaks, HLK coverage, cursor-shape sideband optimization, and Microsoft
production signing.

## Intended architecture

```text
Windows console session                         Linux host / VMManager

DWM -> IddCx swap chain                         /dev/shm/vmmanager-display-<id>
          |                                                   |
          v                                                   v
VMManager IDD (UMDF) -> D3D11 staging -> IVSHMEM frame ring -> Qt display widget
          ^                                                   |
          |                                                   v
VHF + session helper <- libvirt virtio-serial channel <- keyboard/pointer events
```

The existing VNC or SPICE console remains attached as the boot, recovery, lock-screen, and driver-install fallback. It is not used for the high-refresh pixels.

## Frame transport v1

Use a fixed 4 KiB little-endian control header followed by three packed BGRA frame slots. A 64 MiB region is ample for triple-buffered 1080p frames.

Header fields:

- magic, protocol version, header size, region size, producer state, generation
- width, height, packed stride, DXGI format, refresh numerator and denominator
- slot count, slot byte size, current slot, frame sequence
- Windows QPC value and frequency
- optional cursor sequence and shape offset for a later revision

Publication rules:

1. The producer chooses a slot other than the published slot.
2. It copies packed BGRA rows into that slot.
3. It publishes slot metadata, executes a release barrier, then increments the 64-bit frame sequence.
4. The host reads sequence, metadata and pixels, then rereads sequence. A changed or odd sequence means retry on the next presentation tick.

No interrupt is required for v1. The host can check the sequence on each Qt presentation tick. Add `ivshmem-doorbell` only if polling is measurably costly.

## Implementation phases

### 1. Reproducible Windows prototype

- Vendor the minimal Microsoft Indirect Display sample-derived sources under an `experiments/windows-display/` directory, retaining upstream attribution and license.
- Replace sample EDID data with one VMManager monitor and explicit 60/90/120/144 Hz modes.
- Open the IVSHMEM device once in the UMDF host, validate its size, and keep one mapping for the driver's lifetime.
- Reuse D3D11 staging textures instead of allocating one per frame.
- Copy full packed BGRA frames into the triple-buffer ring and publish metadata atomically.
- Keep test signing and Secure Boot off for this phase.

Exit criterion: the Linux host sees changing 1920x1080 frames and monotonically increasing sequence numbers for a 30-minute run, with no UMDF restarts.

### 2. VMManager host viewer

- Add `vmmanager/console/ivshmem.py` with a read-only `mmap`, protocol validation, sequence tracking, and a `QImage` wrapper for the stable frame slot.
- Integrate it as a third console client beside VNC and SPICE, preserving detach, fullscreen, scaling, screenshots, and keyboard-grab behavior.
- Drive repaint from the current `QScreen.refreshRate()` and skip duplicate frame sequences.
- Display transport statistics: guest target rate, acquired rate, displayed rate, dropped frames, and copy latency.
- Treat invalid magic, producer reset, size changes, and VM shutdown as recoverable disconnects.

Exit criterion: 1080p120 desktop interaction is visibly smooth for one hour and the UI thread remains responsive.

### 3. Domain configuration and lifecycle

- Add a dedicated display-relay configuration model instead of overloading the existing Looking Glass `shmem_mb` field.
- Generate a per-domain name such as `vmmanager-display-<uuid-prefix>`; never reuse the global `looking-glass` name.
- Add only that domain's `<shmem model='ivshmem-plain'>` and `org.vmmanager.display.0` virtio-serial channel.
- Discover the live backing-file and channel paths from live XML rather than guessing them.
- Validate backing-file size and ownership before launch, and expose a one-click builder/test setup action separately from normal VM settings.
- Preserve VNC/SPICE and the existing virtual GPU until the relay has connected successfully.

Exit criterion: enabling or disabling the relay changes only the selected powered-off VM and round-trips through libvirt XML tests.

### 4. Refresh and mode control

- The host sends desired width, height and refresh over the control channel when the viewer changes screens or enters fullscreen.
- The Windows per-user helper asks Windows to select an already-advertised IDD mode. The driver does not invent arbitrary timings at runtime in v1.
- Match common rates exactly: 60, 90, 100, 120, 144 and 165 Hz. If the host reports a fractional rate, select the closest advertised rate and report the mismatch in the UI.
- Recreate frame slots only through a generation change so the host never interprets old dimensions with new pixels.

Exit criterion: moving the detached viewer between 60 and 120/144 Hz host monitors changes the Windows target mode and viewer cadence without reconnecting the VM.

### 5. Input

For the prototype, use a per-user Windows helper on the logged-in console session. It receives keyboard, relative mouse, absolute virtual-desktop pointer, wheel, and button events over virtio-serial and calls `SendInput` with `MOUSEEVENTF_VIRTUALDESK`. Keep VNC/SPICE available for sign-in, UAC secure desktop, and recovery.

If input must work at the sign-in screen and secure desktop, add a separate KMDF Virtual HID Framework driver after the display path is stable. That driver is a second signing and security project and should not block the display prototype.

Exit criterion for the helper: correct pointer mapping at every scaling mode, no stuck keys after focus loss, bounded queues, and an explicit release chord. Exit criterion for a later VHF driver: the same behavior on Winlogon and UAC secure desktop.

### 6. Hardening and distribution

- Watchdog producer stalls and cleanly fall back to the normal console.
- Fuzz header values and input/control messages before acting on them.
- Add installer, upgrade, rollback, service recovery, event logging, and crash dumps.
- Replace test certificates with Microsoft-signed packages. Secure Boot can be re-enabled only after every required Windows driver package has a trusted production signature.
- Measure NUMA placement, memory bandwidth, WARP CPU cost, latency, and frame drops at 1080p120, 1440p120, and 4K60 before promising higher modes.

## Expected effort

- Raw IVSHMEM producer plus diagnostic host reader: 2-4 focused days.
- Integrated Qt viewer, lifecycle, and mode control: another 1-2 weeks.
- Per-user input helper and usability polish: about 1 week.
- Secure-desktop VHF input, installer, signing, recovery, and broad testing: another 3-6 weeks.

A useful experimental 1080p120 console is therefore a roughly two-week project. A distributable replacement for the current console path is closer to six to ten weeks, with Microsoft driver signing and input security as the largest non-code risks.

## Builder baseline from the feasibility run

- Windows 11 IoT Enterprise LTSC 2024 evaluation, build 26100
- Visual Studio Community 18 with Windows driver workloads
- WDK and Windows SDK 10.0.28000.2526
- test signing enabled, Secure Boot disabled
- upstream `kvm-guest-drivers-windows` IVSHMEM driver staged as `oem60.inf`
- patched IddCx validation package staged as `oem62.inf`
- dedicated 128 MiB `vmmanager-display-4b80a445790f4708` IVSHMEM device
- normal VirtIO GPU, VNC and SPICE devices retained

Microsoft's optional `IddCxDebugCtrl=0x2200` PNG overlay/capture path repeatedly crashed the UMDF host on this WARP-only setup. The driver is healthy with that optional facility disabled, and the driver's own sampled-texture telemetry is the validation source to retain for the prototype.
