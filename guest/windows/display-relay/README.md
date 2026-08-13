# VMManager Smooth Console for Windows

This directory contains the reproducible Windows guest package exercised on
the `builder` VM:

- `IddSampleDriver.patch` applies the IVSHMEM frame publisher, 1080p high-rate
  modes, and committed-refresh telemetry to Microsoft's Indirect Display
  sample.
- `VMManagerInputHelper.cpp` handles mode control and input over virtio-serial.
- `vhf/` is a KMDF Virtual HID Framework keyboard/absolute-pointer driver;
  the helper uses it when present and falls back to `SendInput`.
- `build.ps1` pins upstream, applies the patch, compiles with the WDK, stages
  symbols and produces `out/VMManagerSmoothConsole.zip`.
- `install.ps1`, `uninstall.ps1` and `health.ps1` provide upgrade, rollback,
  supervised logon startup and a machine-readable health report.

The driver patch is based on `microsoft/Windows-driver-samples` commit
`717778a20ba4dd2440fe609f69153a1f8a64f597`. Retain that repository's license
and attribution when distributing the derived package.

```bat
git clone https://github.com/microsoft/Windows-driver-samples.git
cd Windows-driver-samples
git checkout 717778a20ba4dd2440fe609f69153a1f8a64f597
git apply path\to\IddSampleDriver.patch
msbuild video\IndirectDisplay\IddSampleDriver.sln /m ^
  /p:Configuration=Release /p:Platform=x64
```

`VMManagerInputHelper.cpp` is the user-session half of the high-refresh console's
input path. It opens only the virtio-serial port named
`org.vmmanager.display.0`, validates fixed-size versioned messages, maps pointer
coordinates into the IddCx monitor's virtual-desktop rectangle, and calls
`SendInput`. The same channel accepts a mode request; it chooses the closest
refresh rate that the IddCx monitor already advertises, allowing a detached
viewer moved between host monitors to follow their refresh without inventing
unsafe display timings. VMManager also asks Windows to make the IddCx monitor
primary while keeping the recovery displays attached in their existing
relative layout, so newly opened and restored application windows appear in
the high-refresh console.

With VHF installed, input remains a real HID keyboard and pointer on Winlogon
and a UAC secure desktop. `SendInput` remains an automatic compatibility
fallback. Mode selection and visible-window recovery still run in the logged-in
console session, so the package registers both Windows helpers at logon and
restarts them after failure.

Build from an x64 Visual Studio developer prompt:

```bat
cl.exe /nologo /std:c++17 /EHsc /W4 /DUNICODE /D_UNICODE ^
  /Fe:VMManagerInputHelper.exe VMManagerInputHelper.cpp ^
  setupapi.lib user32.lib /link /SUBSYSTEM:WINDOWS
```

Build and install from an elevated x64 Visual Studio developer prompt:

```powershell
.\build.ps1
Expand-Archive .\out\VMManagerSmoothConsole.zip C:\Temp\VMMSC
C:\Temp\VMMSC\install.ps1
```

The VMManager UI configures a 128 MiB `ivshmem-plain` device by default, with a
per-domain name beginning `vmmanager-display-`, plus the channel named exactly
`org.vmmanager.display.0`. No host socket path or ACL setup is needed: the
viewer opens the channel through libvirt authorization. Keep VNC or SPICE for
early boot, clipboard and recovery. The 3.5-second heartbeat watchdog releases
held input and returns the recovery display if the viewer vanishes.

Builder is intentionally test-signed. Read `SECURITY.md` and use
`prepare-signing.ps1` for the Microsoft production-signing boundary; never
disable Secure Boot or enable test signing on a normal guest.
